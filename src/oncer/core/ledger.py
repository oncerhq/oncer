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

    A FAILED action may take a new payload (nothing happened externally); any other
    status with a different payload raises PayloadConflictError.
    """
    sensitive_fields = tuple(sensitive_fields)
    action_id = derive_action_id(action_type, keys, bucket)
    # Hash the original payload: duplicates must be detected though storage is redacted.
    expected_hash = payload_hash(payload)
    new = NewAction(
        action_id=action_id,
        action_type=action_type,
        connector=connector,
        business_keys=redact(dict(keys), sensitive_fields),
        payload_hash=expected_hash,
        payload=redact(payload, sensitive_fields) if store_payload else None,
        mode=mode,
    )
    row = await store.get_or_create(new)
    if row.payload_hash == expected_hash:
        return row
    if row.status is Status.FAILED:
        return await store.replace_payload(action_id, expected_hash, new.payload)
    raise PayloadConflictError(
        f"{action_id} is already recorded ({row.status}) with a different payload"
    )


async def apply_trigger(
    store: "LedgerStore",
    action_id: str,
    expected: Status,
    trigger: Trigger,
    patch: ActionPatch | None = None,
) -> ActionRow:
    """Move an action from `expected` by `trigger`, using the status machine.

    Raises IllegalTransitionError if `trigger` is not allowed from `expected`, and
    StatusConflictError if the stored status is no longer `expected`.
    """
    target = next_status(expected, trigger)
    return await store.transition(
        action_id, frozenset({expected}), target, patch or ActionPatch()
    )
