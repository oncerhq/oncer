import asyncio
import logging
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from fakes import FakeClock

from oncer.core.clock import SystemClock
from oncer.core.context import Context
from oncer.core.errors import InvalidLeaseKeysError
from oncer.core.executor import Executor
from oncer.core.failures import DefinitiveFailure
from oncer.core.ids import derive_lease_key
from oncer.core.leases import acquire
from oncer.core.ledger import new_intent
from oncer.core.models import ActionPatch, EventType, ListFilter, Mode, NewAction
from oncer.core.payload import Call
from oncer.core.results import AgentMessages, OncerResult, ProbeResult
from oncer.core.spec import ActionSpec
from oncer.core.status import Status
from oncer.store import SqliteStore

MESSAGES = AgentMessages()
ACCOUNT = "account:acme:ana"


def spec(**overrides: object) -> ActionSpec:
    base = ActionSpec(
        action_type="crm.create_contact",
        connector="crm",
        keys=lambda email: {"email": email},
        visibility_delay=0.0,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


async def run(
    store: SqliteStore,
    clock: object,
    execute: object,
    action: ActionSpec | None = None,
    email: str = "a@b.c",
) -> OncerResult[object]:
    executor = Executor[object](
        store=store,
        clock=clock,  # type: ignore[arg-type]
        messages=MESSAGES,
        spec=action or spec(),
        call=Call(args=(email,), kwargs={}, payload={"email": email}),
        execute=execute,  # type: ignore[arg-type]
    )
    return await executor.run()


def returning(value: object = "ok") -> object:
    async def execute(ctx: Context) -> object:
        return value

    return execute


def raising(error: BaseException) -> object:
    async def execute(ctx: Context) -> object:
        raise error

    return execute


async def lease_is_free(store: SqliteStore, clock: FakeClock, action_id: str) -> bool:
    outcome = await store.acquire_leases(action_id, (), "probe-owner", 1)
    if outcome == "acquired":
        await store.release_leases(action_id, (), "probe-owner")
    return outcome == "acquired"


@pytest.mark.parametrize(
    ("execute", "probe", "expected"),
    [
        (returning(), None, Status.COMMITTED),
        (raising(DefinitiveFailure("no")), None, Status.FAILED),
        (raising(TimeoutError()), None, Status.UNKNOWN),
        (returning(), lambda email, ctx: ProbeResult.found("c_1"), Status.COMMITTED),
        (returning(), lambda email, ctx: ProbeResult.ambiguous(), Status.UNKNOWN),
        (returning(), lambda email, ctx: 1 / 0, Status.UNKNOWN),
    ],
)
async def test_leases_are_released_on_every_branch(
    store: SqliteStore,
    clock: FakeClock,
    execute: object,
    probe: object,
    expected: Status,
) -> None:
    result = await run(store, clock, execute, spec(probe=probe))

    assert result.status is expected
    types = [e.type for e in await store.events(result.action_id)]
    assert types.count(EventType.LEASE_ACQUIRED) == 1
    assert types[-1] is EventType.LEASE_RELEASED
    assert await lease_is_free(store, clock, result.action_id)


async def test_lease_is_released_when_the_call_is_cancelled(
    store: SqliteStore, clock: FakeClock
) -> None:
    with pytest.raises(asyncio.CancelledError):
        await run(store, clock, raising(asyncio.CancelledError()))
    (row,) = await store.list(ListFilter())
    assert row.status is Status.UNKNOWN
    assert await lease_is_free(store, clock, row.action_id)


async def hold_account(store: SqliteStore, clock: FakeClock, owner: str) -> None:
    """Another action, run by another worker, is using the shared account."""
    other = await store.get_or_create(
        (await _new_row("x@y.z")).model_copy(update={"action_id": "act_other"})
    )
    await store.acquire_leases(
        other.action_id, (derive_lease_key(ACCOUNT),), owner, 30.0
    )


async def _new_row(email: str) -> NewAction:
    return new_intent(
        action_type="crm.other",
        connector="crm",
        keys={"email": email},
        payload={},
        mode=Mode.ENFORCE,
        sensitive_fields=(),
    )


async def test_busy_shared_resource_returns_a_retryable_busy_failure(
    store: SqliteStore, clock: FakeClock
) -> None:
    await hold_account(store, clock, "other-worker")
    calls: list[Context] = []

    async def execute(ctx: Context) -> str:
        calls.append(ctx)
        return "ok"

    action = spec(lease_keys=lambda email: [ACCOUNT], lease_wait=2.0)
    result = await run(store, clock, execute, action)

    assert calls == []
    assert result.status is Status.FAILED
    assert (result.reason, result.retryable) == ("busy", True)
    assert result.agent_message == MESSAGES.busy
    assert sum(clock.slept) == pytest.approx(2.0)
    row = await store.get(result.action_id)
    assert row.status is Status.PENDING
    busy = [
        e for e in await store.events(row.action_id) if e.type_name == "resource_busy"
    ]
    assert busy[0].data == {
        "shared_keys": [derive_lease_key(ACCOUNT)],
        "waited_seconds": 2.0,
    }


async def test_waits_for_a_shared_resource_that_frees_up(store: SqliteStore) -> None:
    class ReleasingClock(FakeClock):
        async def sleep(self, seconds: float) -> None:
            await super().sleep(seconds)
            await store.release_leases(
                "act_other", (derive_lease_key(ACCOUNT),), "other-worker"
            )

    clock = ReleasingClock()
    await hold_account(store, clock, "other-worker")

    action = spec(lease_keys=lambda email: [ACCOUNT, ACCOUNT])
    result = await run(store, clock, returning(), action)

    assert result.status is Status.COMMITTED
    assert len(clock.slept) == 1


async def test_raw_shared_keys_never_reach_the_database(
    store: SqliteStore, clock: FakeClock, db_path: Path
) -> None:
    await run(store, clock, returning(), spec(lease_keys=lambda email: [ACCOUNT]))
    with closing(sqlite3.connect(db_path)) as connection:
        dump = "\n".join(connection.iterdump())
    assert "acme:ana" not in dump
    assert derive_lease_key(ACCOUNT) in dump


@pytest.mark.parametrize("bad", [[""], ["  "], [7], "account:x", None])
async def test_invalid_lease_keys_raise_before_anything_runs(
    store: SqliteStore, clock: FakeClock, bad: object
) -> None:
    with pytest.raises(InvalidLeaseKeysError):
        await run(store, clock, returning(), spec(lease_keys=lambda email: bad))


async def test_stalled_worker_cannot_overwrite_the_new_owner(
    store: SqliteStore, clock: FakeClock
) -> None:
    takeover: list[OncerResult[object]] = []

    async def stalls_then_succeeds(ctx: Context) -> dict[str, str]:
        # This worker stalls past its lease; another worker takes over meanwhile.
        clock.current += timedelta(seconds=31)
        takeover.append(
            await run(
                store,
                clock,
                returning(),
                spec(probe=lambda email, ctx: ProbeResult.found("c_probe")),
            )
        )
        return {"id": "c_late"}

    action = spec(external_ref=lambda value: value["id"])
    stalled = await run(store, clock, stalls_then_succeeds, action)

    assert takeover[0].status is Status.COMMITTED
    row = await store.get(stalled.action_id)
    # The new owner's write stands; the stalled worker's was rejected.
    assert (row.status, row.resolved_by, row.external_ref) == (
        Status.COMMITTED,
        "probe",
        "c_probe",
    )
    assert stalled.status is Status.COMMITTED
    assert stalled.value is None
    lost = [e for e in await store.events(row.action_id) if e.type_name == "lease_lost"]
    assert [e.data for e in lost] == [
        {"outcome": "succeeded", "external_ref": "c_late"}
    ]


async def test_stalled_worker_error_is_kept_as_evidence(
    store: SqliteStore, clock: FakeClock
) -> None:
    async def stalls_then_times_out(ctx: Context) -> str:
        clock.current += timedelta(seconds=31)
        await run(
            store,
            clock,
            returning(),
            spec(probe=lambda email, ctx: ProbeResult.ambiguous()),
        )
        raise TimeoutError("late")

    stalled = await run(store, clock, stalls_then_times_out)

    assert stalled.status is Status.UNKNOWN
    events = await store.events(stalled.action_id)
    lost = [e.data for e in events if e.type_name == "lease_lost"]
    assert lost == [
        {
            "outcome": "errored",
            "error_type": "TimeoutError",
            "message": "TimeoutError: late",
            "classification": "ambiguous",
        }
    ]


async def test_stalled_worker_cancellation_still_propagates(
    store: SqliteStore, clock: FakeClock
) -> None:
    async def stalls_then_is_cancelled(ctx: Context) -> str:
        clock.current += timedelta(seconds=31)
        await run(store, clock, returning())
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run(store, clock, stalls_then_is_cancelled)
    (row,) = await store.list(ListFilter())
    assert row.status is Status.UNKNOWN


async def test_corrected_payload_is_not_applied_while_another_worker_holds_it(
    store: SqliteStore, clock: FakeClock
) -> None:
    first = await run(store, clock, raising(DefinitiveFailure("bad")))
    await store.acquire_leases(first.action_id, (), "other", 30.0)
    original_hash = (await store.get(first.action_id)).payload_hash

    executor = Executor[object](
        store=store,
        clock=clock,
        messages=MESSAGES,
        spec=spec(),
        call=Call(args=("a@b.c",), kwargs={}, payload={"email": "a@b.c", "fix": 1}),
        execute=returning(),  # type: ignore[arg-type]
    )
    result = await executor.run()

    assert result.agent_message == MESSAGES.in_progress
    assert (await store.get(first.action_id)).payload_hash == original_hash


async def test_heartbeat_keeps_a_long_call_leased(db_path: Path) -> None:
    store = await SqliteStore.open(db_path)  # real time: the TTL really elapses
    body_runs = 0

    async def slow(ctx: Context) -> str:
        nonlocal body_runs
        body_runs += 1
        await asyncio.sleep(0.8)
        return "ok"

    action = spec(lease_ttl=0.3)
    first = asyncio.create_task(run(store, SystemClock(), slow, action))
    await asyncio.sleep(0.5)
    # Past the TTL: without renewal this second run would take over.
    second = await run(store, SystemClock(), slow, action)
    done = await first
    await store.close()

    assert body_runs == 1
    assert second.agent_message == MESSAGES.in_progress
    assert done.status is Status.COMMITTED


async def test_heartbeat_notices_a_lost_lease(
    store: SqliteStore, caplog: pytest.LogCaptureFixture
) -> None:
    clock = SystemClock()
    row = await store.get_or_create(await _new_row("a@b.c"))
    hold = await acquire(store, clock, row.action_id, (), ttl=0.15, wait=0)
    assert not isinstance(hold, str)
    caplog.set_level(logging.WARNING, "oncer")

    await store.release_leases(row.action_id, (), hold.owner)
    await asyncio.sleep(0.2)

    assert hold.lost
    assert "lost the lease" in caplog.text
    await hold.release()


async def test_heartbeat_survives_a_store_error(
    store: SqliteStore,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SystemClock()
    row = await store.get_or_create(await _new_row("a@b.c"))
    failures = [OSError("flaky")]
    renew = store.renew_leases

    async def flaky_renew(*args: object) -> bool:
        if failures:
            raise failures.pop()
        return await renew(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(store, "renew_leases", flaky_renew)
    hold = await acquire(store, clock, row.action_id, (), ttl=0.15, wait=0)
    assert not isinstance(hold, str)
    caplog.set_level(logging.WARNING, "oncer")
    await asyncio.sleep(0.2)

    assert not hold.lost
    assert "retrying" in caplog.text
    await hold.release()


async def test_release_failure_is_logged_not_raised(
    store: SqliteStore,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken_release(*args: object) -> None:
        raise OSError("disk gone")

    monkeypatch.setattr(store, "release_leases", broken_release)
    caplog.set_level(logging.WARNING, "oncer")

    result = await run(store, clock, returning())

    assert result.status is Status.COMMITTED
    assert "releasing leases" in caplog.text


async def test_action_committed_elsewhere_while_waiting_for_the_lease(
    store: SqliteStore, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    acquire_leases = store.acquire_leases

    async def another_worker_finishes_first(action_id: str, *args: object) -> str:
        # Simulates another worker committing between our read and our lease.
        await store.transition(
            action_id, {Status.PENDING}, Status.COMMITTED, ActionPatch()
        )
        monkeypatch.setattr(store, "acquire_leases", acquire_leases)
        return await acquire_leases(action_id, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(store, "acquire_leases", another_worker_finishes_first)
    calls: list[Context] = []

    async def execute(ctx: Context) -> str:
        calls.append(ctx)
        return "ok"

    result = await run(store, clock, execute)

    assert calls == []
    assert result.status is Status.COMMITTED


async def test_stalled_worker_returning_mid_retry_reports_in_progress(
    store: SqliteStore, clock: FakeClock
) -> None:
    new_owner_running = asyncio.Event()
    let_new_owner_finish = asyncio.Event()

    async def new_owner_execute(ctx: Context) -> str:
        new_owner_running.set()
        await let_new_owner_finish.wait()
        return "retried"

    async def stalls_then_returns(ctx: Context) -> str:
        clock.current += timedelta(seconds=31)
        retry = spec(probe=lambda email, ctx: ProbeResult.not_found())
        takeover.append(
            asyncio.create_task(run(store, clock, new_owner_execute, retry))
        )
        await new_owner_running.wait()
        return "late"

    takeover: list[asyncio.Task[OncerResult[object]]] = []
    stalled = await run(store, clock, stalls_then_returns)
    let_new_owner_finish.set()
    finished = await takeover[0]

    assert stalled.status is Status.UNKNOWN
    assert stalled.agent_message == MESSAGES.in_progress
    assert finished.status is Status.COMMITTED
    assert finished.value == "retried"
