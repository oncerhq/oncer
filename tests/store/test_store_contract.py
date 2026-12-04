"""The LedgerStore contract. Every store backend must pass this whole suite.

Backends are selected by the `ledger` fixture; Postgres runs only when
ONCER_TEST_POSTGRES_URL is set.
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from postgres_support import POSTGRES_URL, fresh_schema

from oncer.core.errors import (
    ActionNotFoundError,
    IllegalTransitionError,
    LeaseLostError,
    StatusConflictError,
)
from oncer.core.models import (
    ActionPatch,
    ActionRow,
    EventFilter,
    EventType,
    ListFilter,
    Mode,
    NewAction,
    NewEvent,
    NewShadowIssue,
    ShadowIssueFilter,
    ShadowIssueType,
)
from oncer.core.redact import redact, redact_text
from oncer.core.status import Status
from oncer.core.timestamps import parse_timestamp
from oncer.store import SqliteStore
from oncer.store.base import LedgerStore


@pytest.fixture(params=["sqlite", "postgres"])
async def ledger(
    request: pytest.FixtureRequest, db_path: Path
) -> AsyncIterator[LedgerStore]:
    if request.param == "sqlite":
        async with await SqliteStore.open(db_path) as sqlite_store:
            yield sqlite_store
        return
    if not POSTGRES_URL:
        pytest.skip("set ONCER_TEST_POSTGRES_URL to run against Postgres")
    from oncer.store.postgres import PostgresStore

    async with fresh_schema() as url, await PostgresStore.open(url) as postgres_store:
        yield postgres_store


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


async def created(ledger: LedgerStore, action_id: str = "act_one") -> ActionRow:
    return await ledger.get_or_create(new_action(action_id))


async def test_get_or_create_inserts_a_pending_row(ledger: LedgerStore) -> None:
    row = await created(ledger)
    assert row.status is Status.PENDING
    assert row.attempts == 0
    assert row.business_keys == {"email": "a@example.com"}
    assert row.created_at == row.updated_at
    assert row.created_at.tzinfo is UTC
    [event] = await ledger.events(row.action_id)
    assert event.type is EventType.INTENT_RECORDED
    assert event.data == {"action_type": "crm.create_contact", "mode": "enforce"}


async def test_get_or_create_returns_the_existing_row_unchanged(
    ledger: LedgerStore,
) -> None:
    first = await created(ledger)
    again = await ledger.get_or_create(new_action(payload_hash="hash-2"))
    assert again == first
    assert len(await ledger.events(first.action_id)) == 1


async def test_concurrent_creates_on_one_store_make_one_row(
    ledger: LedgerStore,
) -> None:
    rows = await asyncio.gather(*(created(ledger) for _ in range(20)))
    assert len({row.model_dump_json() for row in rows}) == 1
    assert len(await ledger.events("act_one")) == 1


async def test_transition_applies_the_patch_and_logs_the_change(
    ledger: LedgerStore,
) -> None:
    await created(ledger)
    row = await ledger.transition(
        "act_one",
        {Status.PENDING},
        Status.IN_FLIGHT,
        ActionPatch(increment_attempts=True),
    )
    row = await ledger.transition(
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
        e.data for e in await ledger.events("act_one") if e.type == "status_changed"
    ]
    assert changes == [
        {"from": "PENDING", "to": "IN_FLIGHT"},
        {"from": "IN_FLIGHT", "to": "UNKNOWN"},
    ]


async def test_empty_patch_fields_leave_values_alone(ledger: LedgerStore) -> None:
    await created(ledger)
    await ledger.transition(
        "act_one", {Status.PENDING}, Status.IN_FLIGHT, ActionPatch(external_ref="x-1")
    )
    row = await ledger.transition(
        "act_one", {Status.IN_FLIGHT}, Status.COMMITTED, ActionPatch()
    )
    assert row.external_ref == "x-1"
    assert row.attempts == 0


async def test_transition_rejects_a_stale_from_status(ledger: LedgerStore) -> None:
    await created(ledger)
    with pytest.raises(StatusConflictError, match="act_one is PENDING"):
        await ledger.transition(
            "act_one", {Status.IN_FLIGHT}, Status.COMMITTED, ActionPatch()
        )


async def test_transition_rejects_an_illegal_edge_even_when_called_directly(
    ledger: LedgerStore,
) -> None:
    before = await created(ledger)
    with pytest.raises(IllegalTransitionError):
        await ledger.transition(
            "act_one", {Status.PENDING}, Status.FAILED, ActionPatch(external_ref="x")
        )
    assert await ledger.list(ListFilter()) == [before]
    assert len(await ledger.events("act_one")) == 1


async def test_transition_of_a_missing_action(ledger: LedgerStore) -> None:
    with pytest.raises(ActionNotFoundError, match="act_missing"):
        await ledger.transition(
            "act_missing", {Status.PENDING}, Status.IN_FLIGHT, ActionPatch()
        )


async def test_append_event_and_read_back_in_order(ledger: LedgerStore) -> None:
    await created(ledger)
    await ledger.append_event(
        NewEvent(action_id="act_one", type=EventType.GUARD_CHECKED)
    )
    await ledger.append_event(
        NewEvent(
            action_id="act_one",
            type=EventType.NEEDS_HUMAN,
            data=redact({"reason": "two matching contacts"}, ()),
        )
    )
    events = await ledger.events("act_one")
    assert [e.type for e in events] == [
        EventType.INTENT_RECORDED,
        EventType.GUARD_CHECKED,
        EventType.NEEDS_HUMAN,
    ]
    assert events[2].data == {"reason": "two matching contacts"}
    assert [e.id for e in events] == sorted(e.id for e in events)


async def test_append_event_for_a_missing_action(ledger: LedgerStore) -> None:
    with pytest.raises(ActionNotFoundError):
        await ledger.append_event(
            NewEvent(action_id="act_missing", type=EventType.PROBE_RUN)
        )


async def test_events_of_an_unknown_action_are_empty(ledger: LedgerStore) -> None:
    assert await ledger.events("act_missing") == []


async def test_find_events_across_actions_by_type_time_and_limit(
    ledger: LedgerStore,
) -> None:
    assert await ledger.find_events(EventFilter()) == []
    await created(ledger, "act_one")
    await created(ledger, "act_two")
    for action_id in ("act_one", "act_two", "act_one"):
        await ledger.append_event(
            NewEvent(
                action_id=action_id,
                type=EventType.SHADOW_FINDING,
                data=redact({"finding": "would_block_duplicate"}, ()),
            )
        )
    await ledger.append_event(NewEvent(action_id="act_two", type=EventType.PROBE_RUN))

    everything = await ledger.find_events(EventFilter())
    assert len(everything) == 6  # two intents, three findings, one probe
    assert [e.id for e in everything] == sorted(e.id for e in everything)

    findings = await ledger.find_events(EventFilter(types=(EventType.SHADOW_FINDING,)))
    assert [e.action_id for e in findings] == ["act_one", "act_two", "act_one"]
    assert findings[0].data == {"finding": "would_block_duplicate"}

    two_types = EventFilter(types=(EventType.SHADOW_FINDING, EventType.PROBE_RUN))
    assert len(await ledger.find_events(two_types)) == 4
    assert len(await ledger.find_events(EventFilter(limit=2))) == 2

    future = datetime.now(UTC) + timedelta(hours=1)
    assert await ledger.find_events(EventFilter(since=future)) == []
    past = datetime.now(UTC) - timedelta(hours=1)
    assert len(await ledger.find_events(EventFilter(since=past))) == 6


async def test_list_filters_and_orders_newest_first(ledger: LedgerStore) -> None:
    await ledger.get_or_create(new_action("act_a", connector="crm"))
    await ledger.get_or_create(new_action("act_b", connector="stripe"))
    await ledger.get_or_create(
        new_action("act_c", connector="crm", action_type="crm.create_deal")
    )
    await ledger.transition("act_b", {Status.PENDING}, Status.IN_FLIGHT, ActionPatch())

    def ids(rows: list[ActionRow]) -> list[str]:
        return [row.action_id for row in rows]

    assert ids(await ledger.list(ListFilter())) == ["act_c", "act_b", "act_a"]
    assert ids(await ledger.list(ListFilter(connector="crm"))) == ["act_c", "act_a"]
    assert ids(await ledger.list(ListFilter(status=Status.IN_FLIGHT))) == ["act_b"]
    assert ids(await ledger.list(ListFilter(action_type="crm.create_deal"))) == [
        "act_c"
    ]
    assert ids(await ledger.list(ListFilter(limit=2))) == ["act_c", "act_b"]
    future = datetime.now(UTC) + timedelta(hours=1)
    past = datetime.now(UTC) - timedelta(hours=1)
    assert await ledger.list(ListFilter(since=future)) == []
    assert len(await ledger.list(ListFilter(since=past))) == 3


def test_store_implements_the_ledger_protocol(ledger: LedgerStore) -> None:
    assert isinstance(ledger, LedgerStore)


async def test_transition_records_shadow_findings(ledger: LedgerStore) -> None:
    await created(ledger)
    row = await ledger.transition(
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


async def test_get_returns_the_row_or_raises(ledger: LedgerStore) -> None:
    row = await ledger.get_or_create(new_action())
    assert await ledger.get(row.action_id) == row
    with pytest.raises(ActionNotFoundError):
        await ledger.get("act_missing")


@pytest.mark.parametrize("status", [Status.PENDING, Status.IN_FLIGHT])
async def test_replace_payload_only_from_failed(
    ledger: LedgerStore, status: Status
) -> None:
    row = await ledger.get_or_create(new_action())
    if status is Status.IN_FLIGHT:
        await ledger.transition(row.action_id, {Status.PENDING}, status, ActionPatch())
    with pytest.raises(StatusConflictError):
        await ledger.replace_payload(row.action_id, "f" * 64, None)
    assert (await ledger.get(row.action_id)).payload_hash == row.payload_hash


async def test_replace_payload_on_failed_records_both_hashes(
    ledger: LedgerStore,
) -> None:
    row = await ledger.get_or_create(new_action())
    await ledger.transition(
        row.action_id, {Status.PENDING}, Status.IN_FLIGHT, ActionPatch()
    )
    await ledger.transition(
        row.action_id, {Status.IN_FLIGHT}, Status.FAILED, ActionPatch()
    )

    replaced = await ledger.replace_payload(
        row.action_id, "f" * 64, redact({"name": "new"}, ())
    )

    assert replaced.status is Status.FAILED
    assert replaced.payload_hash == "f" * 64
    assert replaced.payload == {"name": "new"}
    last = (await ledger.events(row.action_id))[-1]
    assert last.type is EventType.PAYLOAD_REPLACED
    assert last.data == {
        "old_payload_hash": row.payload_hash,
        "new_payload_hash": "f" * 64,
    }


def issue(action_type: str = "crm.create_contact") -> NewShadowIssue:
    return NewShadowIssue(
        action_type=action_type,
        connector="crm",
        issue=ShadowIssueType.INVALID_BUSINESS_KEYS,
        error_type="InvalidBusinessKeysError",
    )


async def test_shadow_issues_are_recorded_and_listed_newest_first(
    ledger: LedgerStore,
) -> None:
    assert await ledger.shadow_issues(ShadowIssueFilter()) == []
    await ledger.record_shadow_issue(issue("crm.a"))
    await ledger.record_shadow_issue(issue("crm.b"))

    issues = await ledger.shadow_issues(ShadowIssueFilter())

    assert [i.action_type for i in issues] == ["crm.b", "crm.a"]
    assert issues[0].issue == "invalid_business_keys"
    assert issues[0].error_type == "InvalidBusinessKeysError"
    assert issues[0].at.tzinfo is not None
    limited = await ledger.shadow_issues(ShadowIssueFilter(limit=1))
    assert [i.action_type for i in limited] == ["crm.b"]
    future = datetime.now(UTC) + timedelta(hours=1)
    assert await ledger.shadow_issues(ShadowIssueFilter(since=future)) == []
    past = datetime.now(UTC) - timedelta(hours=1)
    assert len(await ledger.shadow_issues(ShadowIssueFilter(since=past))) == 2


# Leases expire by each store's own clock, which tests can't move, so lease tests
# use short real TTLs: SHORT leases expire during a test, LONG ones never do.
SHORT = 0.3
LONG = 30.0


async def expire() -> None:
    """Wait until every SHORT lease has expired."""
    await asyncio.sleep(SHORT + 0.1)


async def statuses_seen(ledger: LedgerStore, action_id: str) -> list[object]:
    return [
        e.data
        for e in await ledger.events(action_id)
        if e.type is EventType.STATUS_CHANGED
    ]


async def in_flight(
    ledger: LedgerStore, owner: str = "w1", ttl: float = SHORT
) -> ActionRow:
    await created(ledger)
    assert await ledger.acquire_leases("act_one", [], owner, ttl) == "acquired"
    return await ledger.transition(
        "act_one", {Status.PENDING}, Status.IN_FLIGHT, ActionPatch(), owner=owner
    )


async def test_acquire_a_free_lease_and_log_it(ledger: LedgerStore) -> None:
    await created(ledger)
    before = datetime.now(UTC)
    outcome = await ledger.acquire_leases("act_one", ["res_a"], "w1", LONG)
    after = datetime.now(UTC)

    assert outcome == "acquired"
    last = (await ledger.events("act_one"))[-1]
    assert last.type is EventType.LEASE_ACQUIRED
    assert isinstance(last.data, dict)
    assert (last.data["owner"], last.data["shared_keys"]) == ("w1", ["res_a"])
    expires_at = parse_timestamp(str(last.data["expires_at"]))
    # The store's clock may differ slightly from this process's.
    slack = timedelta(seconds=1)
    window = (
        before + timedelta(seconds=LONG) - slack,
        after + timedelta(seconds=LONG) + slack,
    )
    assert window[0] <= expires_at <= window[1]


async def test_live_leases_held_by_others_are_busy(ledger: LedgerStore) -> None:
    await created(ledger)
    await created(ledger, "act_two")
    await ledger.acquire_leases("act_one", ["res_a"], "w1", LONG)

    assert await ledger.acquire_leases("act_one", [], "w2", LONG) == "action_busy"
    assert await ledger.acquire_leases("act_two", ["res_a"], "w2", LONG) == (
        "shared_busy"
    )


async def test_acquire_is_all_or_nothing(ledger: LedgerStore) -> None:
    await created(ledger)
    await created(ledger, "act_two")
    await ledger.acquire_leases("act_one", ["res_b"], "w1", LONG)

    outcome = await ledger.acquire_leases("act_two", ["res_a", "res_b"], "w2", LONG)

    assert outcome == "shared_busy"
    # Nothing was taken: a third worker can still get res_a and act_two.
    assert await ledger.acquire_leases("act_two", ["res_a"], "w3", LONG) == ("acquired")


async def test_owner_can_reacquire_its_own_leases(ledger: LedgerStore) -> None:
    await created(ledger)
    await ledger.acquire_leases("act_one", ["res_a"], "w1", LONG)
    assert await ledger.acquire_leases("act_one", ["res_a"], "w1", LONG) == ("acquired")


async def test_expired_leases_are_taken_over(ledger: LedgerStore) -> None:
    await created(ledger)
    await ledger.acquire_leases("act_one", ["res_a"], "w1", SHORT)
    await expire()
    assert await ledger.acquire_leases("act_one", ["res_a"], "w2", LONG) == ("acquired")
    assert (await ledger.get("act_one")).status is Status.PENDING


async def test_taking_over_an_in_flight_action_moves_it_to_unknown(
    ledger: LedgerStore,
) -> None:
    await in_flight(ledger, "w1")
    await expire()

    assert await ledger.acquire_leases("act_one", [], "w2", LONG) == "acquired"

    assert (await ledger.get("act_one")).status is Status.UNKNOWN
    assert (await statuses_seen(ledger, "act_one"))[-1] == {
        "from": "IN_FLIGHT",
        "to": "UNKNOWN",
        "reason": "lease_expired",
    }


async def test_fenced_write_by_a_stale_owner_is_rejected(ledger: LedgerStore) -> None:
    await in_flight(ledger, "w1")
    await expire()
    await ledger.acquire_leases("act_one", [], "w2", LONG)
    before = await ledger.get("act_one")

    with pytest.raises(LeaseLostError):
        await ledger.transition(
            "act_one", {Status.UNKNOWN}, Status.COMMITTED, ActionPatch(), owner="w1"
        )

    assert await ledger.get("act_one") == before
    row = await ledger.transition(
        "act_one",
        {Status.UNKNOWN},
        Status.COMMITTED,
        ActionPatch(resolved_by="probe"),
        owner="w2",
    )
    assert row.status is Status.COMMITTED


async def test_fenced_write_without_any_lease_is_rejected(ledger: LedgerStore) -> None:
    await created(ledger)
    with pytest.raises(LeaseLostError):
        await ledger.transition(
            "act_one", {Status.PENDING}, Status.IN_FLIGHT, ActionPatch(), owner="w1"
        )


async def test_expired_but_untaken_lease_still_fences_for_its_owner(
    ledger: LedgerStore,
) -> None:
    await in_flight(ledger, "w1")
    await expire()
    row = await ledger.transition(
        "act_one", {Status.IN_FLIGHT}, Status.COMMITTED, ActionPatch(), owner="w1"
    )
    assert row.status is Status.COMMITTED


async def test_replace_payload_is_fenced(ledger: LedgerStore) -> None:
    await in_flight(ledger, "w1")
    await ledger.transition(
        "act_one", {Status.IN_FLIGHT}, Status.FAILED, ActionPatch(), owner="w1"
    )
    with pytest.raises(LeaseLostError):
        await ledger.replace_payload("act_one", "f" * 64, None, owner="w2")
    replaced = await ledger.replace_payload("act_one", "f" * 64, None, owner="w1")
    assert replaced.payload_hash == "f" * 64


async def test_renew_extends_only_leases_still_held(ledger: LedgerStore) -> None:
    await created(ledger)
    await ledger.acquire_leases("act_one", ["res_a"], "w1", SHORT)

    assert await ledger.renew_leases("act_one", ["res_a"], "w1", LONG)
    await expire()
    # Renewed, so the original SHORT expiry no longer applies.
    assert await ledger.acquire_leases("act_one", [], "w2", LONG) == "action_busy"
    assert not await ledger.renew_leases("act_one", ["res_a"], "w2", LONG)

    assert await ledger.renew_leases("act_one", ["res_a"], "w1", SHORT)
    await expire()
    assert await ledger.acquire_leases("act_one", ["res_a"], "w2", LONG) == ("acquired")
    assert not await ledger.renew_leases("act_one", ["res_a"], "w1", LONG)


async def test_renew_fails_if_any_lease_was_lost(ledger: LedgerStore) -> None:
    await created(ledger)
    await created(ledger, "act_two")
    await ledger.acquire_leases("act_one", ["res_a", "res_b"], "w1", SHORT)
    await expire()
    await ledger.acquire_leases("act_two", ["res_b"], "w2", LONG)

    assert not await ledger.renew_leases("act_one", ["res_a", "res_b"], "w1", LONG)
    # Nothing was extended: the action lease is still expired and can be taken.
    assert await ledger.acquire_leases("act_one", [], "w3", LONG) == "acquired"


async def test_release_drops_only_own_leases_and_logs_it(ledger: LedgerStore) -> None:
    await created(ledger)
    await ledger.acquire_leases("act_one", ["res_a"], "w1", LONG)

    await ledger.release_leases("act_one", ["res_a"], "w2")
    assert await ledger.acquire_leases("act_one", [], "w3", LONG) == "action_busy"

    await ledger.release_leases("act_one", ["res_a"], "w1")
    assert (await ledger.events("act_one"))[-1].type is EventType.LEASE_RELEASED
    assert await ledger.acquire_leases("act_one", ["res_a"], "w3", LONG) == ("acquired")
    events_before = len(await ledger.events("act_one"))
    await ledger.release_leases("act_one", ["res_a"], "w1")
    assert len(await ledger.events("act_one")) == events_before


async def test_recover_expired_moves_stuck_actions_only(ledger: LedgerStore) -> None:
    await in_flight(ledger, "w1")
    await created(ledger, "act_live")
    await ledger.acquire_leases("act_live", [], "w2", LONG)
    await ledger.transition(
        "act_live", {Status.PENDING}, Status.IN_FLIGHT, ActionPatch(), owner="w2"
    )
    # An IN_FLIGHT row with no lease at all (e.g. written before leases existed).
    await created(ledger, "act_orphan")
    await ledger.transition(
        "act_orphan", {Status.PENDING}, Status.IN_FLIGHT, ActionPatch()
    )
    await expire()

    recovered = await ledger.recover_expired()

    assert recovered == ["act_one", "act_orphan"]
    assert (await ledger.get("act_one")).status is Status.UNKNOWN
    assert (await ledger.get("act_live")).status is Status.IN_FLIGHT
    assert await ledger.recover_expired() == []
    with pytest.raises(LeaseLostError):
        await ledger.transition(
            "act_one", {Status.UNKNOWN}, Status.FAILED, ActionPatch(), owner="w1"
        )


async def test_acquire_for_a_missing_action(ledger: LedgerStore) -> None:
    with pytest.raises(ActionNotFoundError):
        await ledger.acquire_leases("act_missing", [], "w1", LONG)
