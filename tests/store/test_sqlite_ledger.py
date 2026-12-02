import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from oncer.core.errors import (
    ActionNotFoundError,
    IllegalTransitionError,
    StatusConflictError,
)
from oncer.core.models import (
    ActionPatch,
    ActionRow,
    EventType,
    ListFilter,
    Mode,
    NewAction,
    NewEvent,
    UnknownEventType,
)
from oncer.core.redact import redact, redact_text
from oncer.core.status import Status
from oncer.store import SqliteStore
from oncer.store.base import LedgerStore


def new_action(action_id: str = "act_one", **overrides: object) -> NewAction:
    fields: dict[str, object] = {
        "action_id": action_id,
        "action_type": "crm.create_contact",
        "connector": "crm",
        "business_keys": redact({"email": "a@example.com"}, ()),
        "payload_hash": "hash-1",
        "mode": Mode.ENFORCE,
    }
    fields.update(overrides)
    return NewAction.model_validate(fields)


async def created(store: SqliteStore, action_id: str = "act_one") -> ActionRow:
    return await store.get_or_create(new_action(action_id))


async def test_get_or_create_inserts_a_pending_row(store: SqliteStore) -> None:
    row = await created(store)
    assert row.status is Status.PENDING
    assert row.attempts == 0
    assert row.business_keys == {"email": "a@example.com"}
    assert row.created_at == row.updated_at
    assert row.created_at.tzinfo is UTC
    [event] = await store.events(row.action_id)
    assert event.type is EventType.INTENT_RECORDED
    assert event.data == {"action_type": "crm.create_contact", "mode": "enforce"}


async def test_get_or_create_returns_the_existing_row_unchanged(
    store: SqliteStore,
) -> None:
    first = await created(store)
    again = await store.get_or_create(new_action(payload_hash="hash-2"))
    assert again == first
    assert len(await store.events(first.action_id)) == 1


async def test_concurrent_creates_on_one_store_make_one_row(
    store: SqliteStore,
) -> None:
    rows = await asyncio.gather(*(created(store) for _ in range(20)))
    assert len({row.model_dump_json() for row in rows}) == 1
    assert len(await store.events("act_one")) == 1


async def test_transition_applies_the_patch_and_logs_the_change(
    store: SqliteStore,
) -> None:
    await created(store)
    row = await store.transition(
        "act_one",
        {Status.PENDING},
        Status.IN_FLIGHT,
        ActionPatch(increment_attempts=True),
    )
    row = await store.transition(
        "act_one",
        {Status.IN_FLIGHT},
        Status.UNKNOWN,
        ActionPatch(
            evidence=redact({"status_code": 504}, ()),
            last_error=redact_text("gateway timeout"),
        ),
    )
    assert (row.status, row.attempts) == (Status.UNKNOWN, 1)
    assert row.evidence == {"status_code": 504}
    assert row.last_error == "gateway timeout"
    assert row.updated_at >= row.created_at
    changes = [
        e.data for e in await store.events("act_one") if e.type == "status_changed"
    ]
    assert changes == [
        {"from": "PENDING", "to": "IN_FLIGHT"},
        {"from": "IN_FLIGHT", "to": "UNKNOWN"},
    ]


async def test_empty_patch_fields_leave_values_alone(store: SqliteStore) -> None:
    await created(store)
    await store.transition(
        "act_one", {Status.PENDING}, Status.IN_FLIGHT, ActionPatch(external_ref="x-1")
    )
    row = await store.transition(
        "act_one", {Status.IN_FLIGHT}, Status.COMMITTED, ActionPatch()
    )
    assert row.external_ref == "x-1"
    assert row.attempts == 0


async def test_transition_rejects_a_stale_from_status(store: SqliteStore) -> None:
    await created(store)
    with pytest.raises(StatusConflictError, match="act_one is PENDING"):
        await store.transition(
            "act_one", {Status.IN_FLIGHT}, Status.COMMITTED, ActionPatch()
        )


async def test_transition_rejects_an_illegal_edge_even_when_called_directly(
    store: SqliteStore,
) -> None:
    before = await created(store)
    with pytest.raises(IllegalTransitionError):
        await store.transition(
            "act_one", {Status.PENDING}, Status.FAILED, ActionPatch(external_ref="x")
        )
    assert await store.list(ListFilter()) == [before]
    assert len(await store.events("act_one")) == 1


async def test_transition_of_a_missing_action(store: SqliteStore) -> None:
    with pytest.raises(ActionNotFoundError, match="act_missing"):
        await store.transition(
            "act_missing", {Status.PENDING}, Status.IN_FLIGHT, ActionPatch()
        )


async def test_append_event_and_read_back_in_order(store: SqliteStore) -> None:
    await created(store)
    await store.append_event(
        NewEvent(action_id="act_one", type=EventType.GUARD_CHECKED)
    )
    await store.append_event(
        NewEvent(
            action_id="act_one",
            type=EventType.NEEDS_HUMAN,
            data=redact({"reason": "two matching contacts"}, ()),
        )
    )
    events = await store.events("act_one")
    assert [e.type for e in events] == [
        EventType.INTENT_RECORDED,
        EventType.GUARD_CHECKED,
        EventType.NEEDS_HUMAN,
    ]
    assert events[2].data == {"reason": "two matching contacts"}
    assert [e.id for e in events] == sorted(e.id for e in events)


async def test_append_event_for_a_missing_action(store: SqliteStore) -> None:
    with pytest.raises(ActionNotFoundError):
        await store.append_event(
            NewEvent(action_id="act_missing", type=EventType.PROBE_RUN)
        )


async def test_events_of_an_unknown_action_are_empty(store: SqliteStore) -> None:
    assert await store.events("act_missing") == []


def test_unknown_event_types_are_rejected() -> None:
    with pytest.raises(ValidationError):
        NewEvent(action_id="act_one", type="made_up")


@pytest.mark.parametrize(
    "build",
    [
        lambda: NewEvent(
            action_id="a",
            type=EventType.PROBE_RUN,
            data={"password": "p"},
        ),
        lambda: ActionPatch(evidence={"token": "t"}),
        lambda: ActionPatch(last_error="Bearer abc"),
        lambda: new_action(business_keys={"email": "a@example.com"}),
    ],
)
def test_unredacted_data_cannot_reach_the_store(build: object) -> None:
    with pytest.raises(ValidationError):
        build()  # type: ignore[operator]


@pytest.mark.parametrize(
    "value", ["probe", "response", "native_idempotency", "human:jay"]
)
def test_resolved_by_accepts_known_resolvers(value: str) -> None:
    assert ActionPatch(resolved_by=value).resolved_by == value


@pytest.mark.parametrize("value", ["llm", "human:", "Probe", ""])
def test_resolved_by_rejects_anything_else(value: str) -> None:
    with pytest.raises(ValidationError):
        ActionPatch(resolved_by=value)


async def test_list_filters_and_orders_newest_first(store: SqliteStore) -> None:
    await store.get_or_create(new_action("act_a", connector="crm"))
    await store.get_or_create(new_action("act_b", connector="stripe"))
    await store.get_or_create(
        new_action("act_c", connector="crm", action_type="crm.create_deal")
    )
    await store.transition("act_b", {Status.PENDING}, Status.IN_FLIGHT, ActionPatch())

    def ids(rows: list[ActionRow]) -> list[str]:
        return [row.action_id for row in rows]

    assert ids(await store.list(ListFilter())) == ["act_c", "act_b", "act_a"]
    assert ids(await store.list(ListFilter(connector="crm"))) == ["act_c", "act_a"]
    assert ids(await store.list(ListFilter(status=Status.IN_FLIGHT))) == ["act_b"]
    assert ids(await store.list(ListFilter(action_type="crm.create_deal"))) == ["act_c"]
    assert ids(await store.list(ListFilter(limit=2))) == ["act_c", "act_b"]
    future = datetime.now(UTC) + timedelta(hours=1)
    past = datetime.now(UTC) - timedelta(hours=1)
    assert await store.list(ListFilter(since=future)) == []
    assert len(await store.list(ListFilter(since=past))) == 3


def test_sqlite_store_implements_the_ledger_protocol(store: SqliteStore) -> None:
    assert isinstance(store, LedgerStore)


async def test_transition_records_shadow_findings(store: SqliteStore) -> None:
    await created(store)
    row = await store.transition(
        "act_one",
        {Status.PENDING},
        Status.COMMITTED,
        ActionPatch(
            shadow_findings=redact({"findings": ["probe_found_existing"]}, ()),
            resolved_by="probe",
        ),
    )
    assert row.shadow_findings == {"findings": ["probe_found_existing"]}
    assert row.resolved_by == "probe"


async def test_unknown_event_types_load_with_their_raw_name(
    store: SqliteStore,
) -> None:
    await created(store)
    # Simulates a row written by a newer Oncer that knows more event types.
    await store._connection.execute(
        "INSERT INTO oncer_events (action_id, at, type, data)"
        " VALUES ('act_one', '2026-12-02T10:00:00.000000Z', 'added_in_future', NULL)"
    )

    events = await store.events("act_one")

    assert [event.type_name for event in events] == [
        "intent_recorded",
        "added_in_future",
    ]
    assert events[0].type is EventType.INTENT_RECORDED
    assert events[1].type == UnknownEventType(name="added_in_future")
    assert events[1].model_dump(mode="json")["type"] == "added_in_future"
