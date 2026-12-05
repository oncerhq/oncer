"""`oncer list`, `timeline`, `resolve` and `recover`."""

import json
from collections.abc import Sequence

from oncer.cli.durations import Since, format_time
from oncer.cli.stores import CliError
from oncer.cli.text import table as text_table
from oncer.core.errors import (
    ActionBusyError,
    ActionNotFoundError,
    StatusConflictError,
)
from oncer.core.models import ActionEvent, ActionRow, EventType, ListFilter, Mode
from oncer.core.recovery import recover_store
from oncer.core.resolution import resolve
from oncer.core.status import Status
from oncer.core.timeline import describe_event, format_timeline
from oncer.store.base import LedgerStore

NEEDS_A_PERSON = "UNKNOWN (needs a person)"
LAST = "last"


def print_json(value: object) -> None:
    """Pretty JSON on stdout; stored data is already redacted."""
    print(json.dumps(value, indent=2, sort_keys=True, default=str))


async def list_actions(
    store: LedgerStore,
    *,
    status: Status | None,
    action_type: str | None,
    since: Since | None,
    limit: int,
    as_json: bool,
) -> None:
    """Print matching actions, newest first."""
    rows = await store.list(
        ListFilter(
            status=status,
            action_type=action_type,
            since=since.at if since else None,
            limit=limit,
        )
    )
    flagged = {row.action_id for row in rows if await _needs_a_person(store, row)}
    if as_json:
        print_json(
            [
                {**row.model_dump(mode="json"), "needs_human": row.action_id in flagged}
                for row in rows
            ]
        )
        return
    if not rows:
        print("No actions match.")
        return
    table = [("CREATED", "STATUS", "MODE", "TYPE", "ATTEMPTS", "REF", "ACTION ID")]
    for row in rows:
        shown = NEEDS_A_PERSON if row.action_id in flagged else row.status.value
        table.append(
            (
                format_time(row.created_at),
                shown,
                row.mode.value,
                row.action_type,
                str(row.attempts),
                row.external_ref or "-",
                row.action_id,
            )
        )
    print("\n".join(text_table(table)))
    if len(rows) == limit:
        print(f"(showing the newest {limit}; use --limit to see more)")


async def show_timeline(
    store: LedgerStore, action_id: str, *, as_json: bool, brief: bool = False
) -> None:
    """Print one action's state and its events as sentences; `last`: the newest."""
    row = await _newest(store) if action_id == LAST else await _get(store, action_id)
    action_id = row.action_id
    events = await store.events(action_id)
    if as_json:
        print_json(
            {
                "action": row.model_dump(mode="json"),
                "needs_human": waiting_for_a_person(row, events),
                "events": [
                    {
                        **event.model_dump(mode="json"),
                        "text": describe_event(event.type_name, event.data),
                    }
                    for event in events
                ],
            }
        )
        return
    status = NEEDS_A_PERSON if waiting_for_a_person(row, events) else row.status.value
    print(f"{row.action_id}  {row.action_type}  ({row.mode.value} mode)")
    print(f"  Status:       {status}")
    print(f"  Attempts:     {row.attempts}")
    print(f"  External ref: {row.external_ref or '-'}")
    print(f"  Resolved by:  {row.resolved_by or '-'}")
    if not brief:
        print(f"  Keys:         {json.dumps(row.business_keys, sort_keys=True)}")
        print(f"  Created:      {format_time(row.created_at)}")
        print(f"  Updated:      {format_time(row.updated_at)}")
    print()
    for line in format_timeline(events):
        print(f"  {line}")
    if status == NEEDS_A_PERSON:
        print()
        print(
            "  Check the real system, then run: oncer resolve"
            f" {row.action_id} --committed (or --failed) --by <your name>"
        )


async def resolve_action(
    store: LedgerStore,
    action_id: str,
    *,
    committed: bool,
    by: str,
    note: str | None,
    external_ref: str | None = None,
) -> None:
    """Settle an UNKNOWN action through `oncer.resolve()`."""
    if external_ref is not None and not committed:
        raise CliError("--ref goes with --committed: a failed write made no record")
    try:
        status = await resolve(
            action_id,
            committed=committed,
            by=by,
            note=note,
            store=store,
            external_ref=external_ref,
        )
    except ActionNotFoundError:
        raise CliError(f"no action {action_id} in this ledger") from None
    except StatusConflictError:
        row = await store.get(action_id)
        raise CliError(
            f"{action_id} is {row.status.value}, not UNKNOWN; only UNKNOWN actions"
            " can be resolved"
        ) from None
    except (ActionBusyError, ValueError) as error:
        raise CliError(str(error)) from None
    record = "" if external_ref is None else f", record {external_ref.strip()}"
    print(f"{action_id} is now {status.value} (resolved by {by.strip()}{record}).")
    if (await store.get(action_id)).mode is Mode.SHADOW:
        print(
            "This was a shadow-mode action: Oncer only observed it and blocked"
            " nothing. Resolving it records what happened; it changes nothing in"
            " the other system."
        )


async def recover_actions(store: LedgerStore) -> None:
    """Move actions stuck IN_FLIGHT by a dead worker to UNKNOWN."""
    recovered = await recover_store(store)
    if not recovered:
        print("Nothing stuck: no action was IN_FLIGHT with an expired lease.")
        return
    noun = "action" if len(recovered) == 1 else "actions"
    print(f"Moved {len(recovered)} stuck {noun} to UNKNOWN:")
    for action_id in recovered:
        print(f"  {action_id}")
    print("Each is probed on its next run, or settle it with oncer resolve.")


async def _get(store: LedgerStore, action_id: str) -> ActionRow:
    try:
        return await store.get(action_id)
    except ActionNotFoundError:
        raise CliError(f"no action {action_id} in this ledger") from None


async def _newest(store: LedgerStore) -> ActionRow:
    rows = await store.list(ListFilter(limit=1))
    if not rows:
        raise CliError("this ledger has no actions yet")
    return rows[0]


async def _needs_a_person(store: LedgerStore, row: ActionRow) -> bool:
    if row.status is not Status.UNKNOWN:
        return False
    return waiting_for_a_person(row, await store.events(row.action_id))


def waiting_for_a_person(row: ActionRow, events: Sequence[ActionEvent]) -> bool:
    """UNKNOWN, and since it last changed status Oncer said it can't settle it."""
    if row.status is not Status.UNKNOWN:
        return False
    flagged = False
    for event in events:
        if event.type is EventType.STATUS_CHANGED:
            flagged = False
        elif event.type is EventType.NEEDS_HUMAN:
            flagged = True
    return flagged
