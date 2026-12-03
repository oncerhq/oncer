"""Acceptance: the API probe resolves UNKNOWN saves against the demo CRM."""

from collections.abc import AsyncIterator

import httpx
import pytest

import oncer
from apps.demo_crm.client import (
    NewOpportunity,
    classify_api_error,
    create_opportunity,
    find_opportunity,
)
from oncer.core.models import EventType
from oncer.store import SqliteStore

CARLOS = NewOpportunity(name="Carlos", email="carlos@example.com")


@pytest.fixture
async def http(crm: str) -> AsyncIterator[httpx.AsyncClient]:
    # A short timeout, so "dropped" responses become timeouts quickly.
    async with httpx.AsyncClient(base_url=crm, timeout=0.5) as client:
        yield client


def guarded(
    http: httpx.AsyncClient, store: SqliteStore, visibility_delay: float = 0.0
) -> oncer.Action[int]:
    async def create(opportunity: NewOpportunity) -> int:
        return await create_opportunity(http, opportunity)

    async def probe(
        opportunity: NewOpportunity, ctx: oncer.Context
    ) -> oncer.ProbeResult:
        return await find_opportunity(http, opportunity.email)

    return oncer.wrap(
        create,
        type="crm.create_opportunity",
        keys=lambda opportunity: {"email": opportunity.email},
        probe=probe,
        classify_error=classify_api_error,
        external_ref=str,
        visibility_delay=visibility_delay,
        store=store,
    )


async def set_faults(http: httpx.AsyncClient, **faults: object) -> None:
    (await http.post("/_admin/faults", json=faults)).raise_for_status()


async def saved(http: httpx.AsyncClient) -> int:
    return len(
        (await http.get("/api/opportunities", params={"email": CARLOS.email})).json()
    )


async def run(
    http: httpx.AsyncClient, store: SqliteStore, visibility_delay: float = 0.0
) -> oncer.OncerResult[int]:
    result = await guarded(http, store, visibility_delay)(CARLOS)
    assert isinstance(result, oncer.OncerResult)
    return result


@pytest.mark.parametrize(
    ("fault", "resolved_by", "attempts"),
    [
        # Saved, but the answer was lost or failed: the probe finds it.
        ("drop_response", "probe", 1),
        ("error_after_commit", "probe", 1),
        ("slow_save", "probe", 1),
        # Never saved and never answered: the probe says not_found, so it retries.
        ("drop_before_save", "response", 2),
    ],
)
async def test_unknown_saves_end_committed_exactly_once(
    http: httpx.AsyncClient,
    store: SqliteStore,
    fault: str,
    resolved_by: str,
    attempts: int,
) -> None:
    value: object = 2 if fault == "slow_save" else True
    await set_faults(http, **{fault: value, "times": 1})

    result = await run(http, store)

    assert result.status is oncer.Status.COMMITTED
    assert result.attempts == attempts
    assert await saved(http) == 1
    row = await store.get(result.action_id)
    assert row.resolved_by == resolved_by
    assert row.external_ref == "1"


async def test_without_oncer_a_retry_creates_a_duplicate(
    http: httpx.AsyncClient,
) -> None:
    await set_faults(http, drop_response=True, times=1)
    for _ in range(2):  # a plain "retry on timeout" loop
        try:
            await create_opportunity(http, CARLOS)
            break
        except httpx.TimeoutException:
            continue
    assert await saved(http) == 2


async def test_visibility_delay_keeps_the_probe_from_a_false_not_found(
    http: httpx.AsyncClient, store: SqliteStore
) -> None:
    await set_faults(http, drop_response=True, times=1, visibility_delay=0.8)
    result = await run(http, store, visibility_delay=1.0)
    assert result.status is oncer.Status.COMMITTED
    assert result.attempts == 1
    await set_faults(http)  # make everything visible to count it
    assert await saved(http) == 1


async def test_two_matching_records_need_a_human(
    http: httpx.AsyncClient, store: SqliteStore
) -> None:
    for _ in range(2):
        await create_opportunity(http, CARLOS)

    result = await run(http, store)

    assert result.status is oncer.Status.UNKNOWN
    assert await saved(http) == 2
    events = await store.events(result.action_id)
    assert EventType.NEEDS_HUMAN in [event.type for event in events]


async def test_a_validation_error_is_a_definite_failure(
    http: httpx.AsyncClient, store: SqliteStore
) -> None:
    action = guarded(http, store)
    result = await action(NewOpportunity(name="", email="x@example.com"))
    assert isinstance(result, oncer.OncerResult)
    assert result.status is oncer.Status.FAILED


def test_other_errors_are_left_to_oncer() -> None:
    assert classify_api_error(httpx.ReadTimeout("slow")) is None
