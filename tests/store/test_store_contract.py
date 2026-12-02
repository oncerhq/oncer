"""The LedgerStore contract. Every store backend must pass this whole suite.

Backends are selected by the `ledger` fixture; Postgres joins in M5 and runs only
when ONCER_TEST_POSTGRES_URL is set.
"""

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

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
    NewShadowIssue,
    ShadowIssueFilter,
    ShadowIssueType,
)
from oncer.core.redact import redact, redact_text
from oncer.core.status import Status
from oncer.store import SqliteStore
from oncer.store.base import LedgerStore


@pytest.fixture(
    params=[
        "sqlite",
        pytest.param(
            "postgres",
            marks=pytest.mark.skipif(
                not os.environ.get("ONCER_TEST_POSTGRES_URL"),
                reason="set ONCER_TEST_POSTGRES_URL to run against Postgres",
            ),
        ),
    ]
)
async def ledger(
    request: pytest.FixtureRequest, db_path: Path
) -> AsyncIterator[LedgerStore]:
    if request.param == "postgres":
        pytest.skip("PostgresStore arrives in M5")
    opened = await SqliteStore.open(db_path)
    yield opened
    await opened.close()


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
