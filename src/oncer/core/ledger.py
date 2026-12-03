"""Recording intents and applying status triggers: the only way the core writes."""

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING

from oncer.core.errors import PayloadConflictError
from oncer.core.ids import derive_action_id, payload_hash
from oncer.core.models import ActionPatch, ActionRow, Mode, NewAction
from oncer.core.redact import redact
from oncer.core.status import Status, Trigger, next_status

if TYPE_CHECKING:
    from oncer.store.base import LedgerStore


def new_intent(
    *,
    action_type: str,
    connector: str,
    keys: Mapping[str, object],
    payload: object,
    mode: Mode,
    sensitive_fields: Iterable[str],
    bucket: str | None = None,
    store_payload: bool = False,
) -> NewAction:
    """Build the redacted intent row; raises if the business keys are invalid."""
    sensitive_fields = tuple(sensitive_fields)
    return NewAction(
        action_id=derive_action_id(action_type, keys, bucket),
        action_type=action_type,
        connector=connector,
        business_keys=redact(dict(keys), sensitive_fields),
        # Hash the original payload: duplicates must be detected though storage
        # is redacted.
        payload_hash=payload_hash(payload),
        payload=redact(payload, sensitive_fields) if store_payload else None,
        mode=mode,
    )


async def reconcile_payload(
    store: "LedgerStore", row: ActionRow, new: NewAction, owner: str | None = None
) -> ActionRow:
    """Check a recorded row against this call's payload.

    Same payload: the row as is. A FAILED action may take the new payload (nothing
    happened externally); pass the lease `owner` so the replacement is fenced. Any
    other status with a different payload raises PayloadConflictError.
    """
    if row.payload_hash == new.payload_hash:
        return row
    if row.status is Status.FAILED:
        return await store.replace_payload(
            row.action_id, new.payload_hash, new.payload, owner=owner
        )
    raise PayloadConflictError(
        f"{row.action_id} is already recorded ({row.status}) with a different payload"
    )


async def record_intent(
    store: "LedgerStore",
    *,
    action_type: str,
    connector: str,
    keys: Mapping[str, object],
    payload: object,
    mode: Mode,
    sensitive_fields: Iterable[str],
    bucket: str | None = None,
    store_payload: bool = False,
) -> ActionRow:
    """Write the intent row before any external call; return the new or existing row.

    Unfenced: workers holding a lease use new_intent, get_or_create and
    reconcile_payload so a payload replacement is fenced too.
    """
    new = new_intent(
        action_type=action_type,
        connector=connector,
        keys=keys,
        payload=payload,
        mode=mode,
        sensitive_fields=sensitive_fields,
        bucket=bucket,
        store_payload=store_payload,
    )
    return await reconcile_payload(store, await store.get_or_create(new), new)


async def apply_trigger(
    store: "LedgerStore",
    action_id: str,
    expected: Status,
    trigger: Trigger,
    patch: ActionPatch | None = None,
    owner: str | None = None,
) -> ActionRow:
    """Move an action from `expected` by `trigger`, using the status machine.

    Raises IllegalTransitionError if `trigger` is not allowed from `expected`, and
    StatusConflictError if the stored status is no longer `expected`. With `owner`,
    the write is fenced: LeaseLostError if that owner no longer holds the lease.
    """
    target = next_status(expected, trigger)
    return await store.transition(
        action_id, frozenset({expected}), target, patch or ActionPatch(), owner=owner
    )
