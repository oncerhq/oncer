from collections.abc import Mapping, Sequence

import pytest

from oncer.core.errors import (
    IllegalTransitionError,
    PayloadConflictError,
    StatusConflictError,
)
from oncer.core.ids import derive_action_id, payload_hash
from oncer.core.ledger import apply_trigger, record_intent
from oncer.core.models import ActionPatch, ActionRow, EventType, ListFilter, Mode
from oncer.core.redact import REDACTED, redact
from oncer.core.status import Status, Trigger
from oncer.store import SqliteStore

PAYLOAD = {"email": "carlos@example.com", "name": "Carlos", "phone": "+5511999990000"}


async def record(
    store: SqliteStore,
    *,
    keys: Mapping[str, object] | None = None,
    payload: object = PAYLOAD,
    sensitive_fields: Sequence[str] = (),
    store_payload: bool = False,
) -> ActionRow:
    return await record_intent(
        store,
        action_type="crm.create_contact",
        connector="crm",
        keys=keys or {"email": "carlos@example.com"},
        payload=payload,
        mode=Mode.ENFORCE,
        sensitive_fields=sensitive_fields,
        store_payload=store_payload,
    )


async def test_records_a_new_intent_as_pending(store: SqliteStore) -> None:
    row = await record(store)
    assert row.action_id == derive_action_id(
        "crm.create_contact", {"email": "carlos@example.com"}
    )
    assert row.status is Status.PENDING
    assert row.attempts == 0
    assert row.payload is None
    assert row.payload_hash == payload_hash(PAYLOAD)
    events = await store.events(row.action_id)
    assert [event.type for event in events] == [EventType.INTENT_RECORDED]


async def test_same_intent_returns_the_existing_row(store: SqliteStore) -> None:
    first = await record(store)
    second = await record(store)
    assert second == first
    assert len(await store.events(first.action_id)) == 1


async def test_different_payload_for_the_same_id_conflicts(store: SqliteStore) -> None:
    first = await record(store)
    with pytest.raises(PayloadConflictError, match=first.action_id):
        await record(store, payload={**PAYLOAD, "name": "Carla"})
    assert await store.list(ListFilter()) == [first]
    assert len(await store.events(first.action_id)) == 1


async def test_payload_is_stored_only_when_asked_and_always_redacted(
    store: SqliteStore,
) -> None:
    row = await record(
        store, store_payload=True, sensitive_fields=["phone"], payload=PAYLOAD
    )
    assert row.payload == {**PAYLOAD, "phone": REDACTED}
    assert row.payload_hash == payload_hash(PAYLOAD)


async def test_sensitive_business_keys_are_redacted_but_still_key_the_id(
    store: SqliteStore,
) -> None:
    keys = {"phone": "+5511999990000"}
    row = await record(store, keys=keys, sensitive_fields=["phone"])
    assert row.business_keys == {"phone": REDACTED}
    assert row.action_id == derive_action_id("crm.create_contact", keys)


async def test_apply_trigger_follows_the_status_machine(store: SqliteStore) -> None:
    row = await record(store)
    row = await apply_trigger(
        store,
        row.action_id,
        Status.PENDING,
        Trigger.EXECUTE_STARTED,
        ActionPatch(increment_attempts=True),
    )
    assert (row.status, row.attempts) == (Status.IN_FLIGHT, 1)
    row = await apply_trigger(
        store,
        row.action_id,
        Status.IN_FLIGHT,
        Trigger.RESPONSE_SUCCEEDED,
        ActionPatch(external_ref="contact-42", resolved_by="response"),
    )
    assert (row.status, row.external_ref, row.resolved_by) == (
        Status.COMMITTED,
        "contact-42",
        "response",
    )


async def test_apply_trigger_rejects_an_illegal_trigger(store: SqliteStore) -> None:
    row = await record(store)
    with pytest.raises(IllegalTransitionError):
        await apply_trigger(store, row.action_id, Status.PENDING, Trigger.PROBE_FOUND)


async def test_apply_trigger_detects_a_stale_expected_status(
    store: SqliteStore,
) -> None:
    row = await record(store)
    await apply_trigger(store, row.action_id, Status.PENDING, Trigger.EXECUTE_STARTED)
    with pytest.raises(StatusConflictError, match="IN_FLIGHT"):
        await apply_trigger(
            store, row.action_id, Status.PENDING, Trigger.EXECUTE_STARTED
        )


async def test_evidence_is_redacted_before_it_is_stored(store: SqliteStore) -> None:
    row = await record(store)
    await apply_trigger(store, row.action_id, Status.PENDING, Trigger.EXECUTE_STARTED)
    row = await apply_trigger(
        store,
        row.action_id,
        Status.IN_FLIGHT,
        Trigger.RESPONSE_UNCLEAR,
        ActionPatch(evidence=redact({"headers": {"Authorization": "Bearer abc"}}, ())),
    )
    assert row.evidence == {"headers": {"Authorization": REDACTED}}
