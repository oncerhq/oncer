"""Store behaviour that can only be set up through SQLite itself."""

from oncer.core.models import EventType, Mode, NewAction, UnknownEventType
from oncer.core.redact import redact
from oncer.store import SqliteStore


async def created(store: SqliteStore) -> None:
    await store.get_or_create(
        NewAction(
            action_id="act_one",
            action_type="crm.create_contact",
            connector="crm",
            business_keys=redact({"email": "a@example.com"}, ()),
            payload_hash="hash-1",
            mode=Mode.ENFORCE,
        )
    )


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
