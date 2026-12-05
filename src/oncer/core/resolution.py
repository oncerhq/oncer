"""Settling an UNKNOWN action by hand, once a person has checked the real system."""

from oncer.core.clock import SystemClock
from oncer.core.errors import ActionBusyError
from oncer.core.leases import acquire
from oncer.core.ledger import apply_trigger
from oncer.core.models import ActionPatch, EventType, NewEvent
from oncer.core.redact import redact
from oncer.core.status import Status, Trigger
from oncer.store.base import LedgerStore

# Long enough for the two writes below; released straight after.
_LEASE_TTL_SECONDS = 30.0


async def resolve(
    action_id: str,
    *,
    committed: bool,
    by: str,
    note: str | None = None,
    store: LedgerStore | None = None,
    external_ref: str | None = None,
) -> Status:
    """Mark an UNKNOWN action COMMITTED (it happened) or FAILED (it didn't).

    `by` names who checked; it is stored as `resolved_by="human:<by>"`, with `note`
    in a `human_resolved` event. `external_ref` records which record the write
    produced (committed only). Returns the new status. Raises ActionNotFoundError
    for an unknown ID, StatusConflictError if the action isn't UNKNOWN, and
    ActionBusyError if a worker is running it right now.

    Example:
        await oncer.resolve(result.action_id, committed=True, by="jay")
    """
    name = by.strip()
    if not name or "\n" in name:
        raise ValueError("by must name who resolved the action, on one line")
    ref = None if external_ref is None else external_ref.strip()
    if ref is not None and (not ref or "\n" in ref):
        raise ValueError("external_ref must name the record, on one line")
    if ref is not None and not committed:
        raise ValueError(
            "external_ref names the record a write produced; a failed"
            " action produced none"
        )
    if store is None:
        from oncer.config import current_store

        store = await current_store()
    await store.get(action_id)
    # The action lease keeps a running worker (or a probe) from racing this.
    hold = await acquire(
        store, SystemClock(), action_id, (), ttl=_LEASE_TTL_SECONDS, wait=0
    )
    if isinstance(hold, str):
        raise ActionBusyError(f"{action_id} is being run by a worker; try again")
    try:
        trigger = Trigger.HUMAN_COMMITTED if committed else Trigger.HUMAN_FAILED
        row = await apply_trigger(
            store,
            action_id,
            Status.UNKNOWN,
            trigger,
            ActionPatch(resolved_by=f"human:{name}", external_ref=ref),
            owner=hold.owner,
        )
        outcome = "committed" if committed else "failed"
        await store.append_event(
            NewEvent(
                action_id=action_id,
                type=EventType.HUMAN_RESOLVED,
                data=redact(_resolved_data(name, outcome, note, ref), ()),
            )
        )
    finally:
        await hold.release()
    return row.status


def _resolved_data(
    by: str, outcome: str, note: str | None, ref: str | None
) -> dict[str, object]:
    data: dict[str, object] = {"by": by, "outcome": outcome, "note": note}
    if ref is not None:
        data["external_ref"] = ref
    return data
