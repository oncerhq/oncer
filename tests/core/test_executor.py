import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import timedelta

import pytest
from fakes import FakeClock

from oncer.core.context import Context
from oncer.core.errors import PayloadConflictError
from oncer.core.executor import Executor
from oncer.core.failures import DefinitiveFailure
from oncer.core.ledger import apply_trigger, record_intent
from oncer.core.models import ActionEvent, ActionPatch, EventType, ListFilter, Mode
from oncer.core.payload import Call
from oncer.core.redact import REDACTED
from oncer.core.results import AgentMessages, OncerResult, ProbeResult
from oncer.core.spec import ActionSpec
from oncer.core.status import Status, Trigger
from oncer.core.timeline import describe_event
from oncer.store import SqliteStore

PHONE = "+5511999990000"
PAYLOAD = {"email": "carlos@example.com", "phone": PHONE}
MESSAGES = AgentMessages()


class Recorder:
    """An execute function that records each call and plays back scripted outcomes."""

    def __init__(self, *outcomes: object) -> None:
        self.outcomes = list(outcomes) or [{"id": "c_1"}]
        self.contexts: list[Context] = []

    @property
    def calls(self) -> int:
        return len(self.contexts)

    async def __call__(self, ctx: Context) -> object:
        self.contexts.append(ctx)
        outcome = self.outcomes[min(len(self.contexts), len(self.outcomes)) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class Probe:
    def __init__(self, *results: ProbeResult | Exception | object) -> None:
        self.results = list(results)
        self.contexts: list[Context] = []

    def __call__(self, payload: object, ctx: Context) -> object:
        self.contexts.append(ctx)
        result = self.results[min(len(self.contexts), len(self.results)) - 1]
        if isinstance(result, Exception):
            raise result
        return result


def spec(**overrides: object) -> ActionSpec:
    base = ActionSpec(
        action_type="crm.create_contact",
        connector="crm",
        keys=lambda payload: {"email": payload["email"]},
        sensitive_fields=("phone",),
        visibility_delay=5.0,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


async def run(
    store: SqliteStore,
    clock: FakeClock,
    execute: Callable[[Context], Awaitable[object]],
    action: ActionSpec | None = None,
    payload: object = PAYLOAD,
) -> OncerResult[object]:
    executor = Executor[object](
        store=store,
        clock=clock,
        messages=MESSAGES,
        spec=action or spec(),
        call=Call(args=(payload,), kwargs={}, payload={"payload": payload}),
        execute=execute,
    )
    return await executor.run()


LEASE_EVENTS = {EventType.LEASE_ACQUIRED, EventType.LEASE_RELEASED}


async def event_types(store: SqliteStore, action_id: str) -> list[str]:
    """The action's events, minus the lease bookkeeping around every run."""
    return [
        event.type_name
        for event in await store.events(action_id)
        if event.type not in LEASE_EVENTS
    ]


async def work_events(store: SqliteStore, action_id: str) -> list[ActionEvent]:
    return [e for e in await store.events(action_id) if e.type not in LEASE_EVENTS]


async def test_first_run_executes_once_and_commits(
    store: SqliteStore, clock: FakeClock
) -> None:
    execute = Recorder({"id": "c_1"})
    action = spec(external_ref=lambda value: value["id"])
    result = await run(store, clock, execute, action)

    assert result.status is Status.COMMITTED
    assert result.value == {"id": "c_1"}
    assert result.external_ref == "c_1"
    assert result.attempts == 1
    assert result.agent_message == MESSAGES.committed
    assert execute.calls == 1
    row = await store.get(result.action_id)
    assert (row.status, row.resolved_by, row.external_ref) == (
        Status.COMMITTED,
        "response",
        "c_1",
    )
    assert await event_types(store, result.action_id) == [
        "intent_recorded",
        "status_changed",
        "attempt_started",
        "attempt_succeeded",
        "status_changed",
    ]


async def test_rerun_of_committed_action_returns_stored_result_without_calling(
    store: SqliteStore, clock: FakeClock
) -> None:
    action = spec(external_ref=lambda value: value["id"])
    await run(store, clock, Recorder({"id": "c_1"}), action)
    execute = Recorder({"id": "c_2"})

    result = await run(store, clock, execute, action)

    assert execute.calls == 0
    assert result.status is Status.COMMITTED
    assert result.value is None
    assert result.external_ref == "c_1"


async def test_result_evidence_keeps_a_redacted_copy_of_the_value(
    store: SqliteStore, clock: FakeClock
) -> None:
    def keep(value: object) -> object:
        return {"saved": value}

    action = spec(result_evidence=keep)
    first = await run(store, clock, Recorder({"id": "c_1", "phone": PHONE}), action)
    assert first.evidence == {"saved": {"id": "c_1", "phone": REDACTED}}

    again = await run(store, clock, Recorder(), action)
    assert (again.value, again.evidence) == (None, first.evidence)
    row = await store.get(first.action_id)
    assert PHONE not in str(row.evidence)


async def test_a_broken_result_evidence_function_still_commits(
    store: SqliteStore, clock: FakeClock
) -> None:
    def broken(value: object) -> object:
        raise KeyError("id")

    result = await run(store, clock, Recorder(), spec(result_evidence=broken))
    assert (result.status, result.evidence) == (Status.COMMITTED, None)
    [succeeded] = [
        e
        for e in await store.events(result.action_id)
        if e.type is EventType.ATTEMPT_SUCCEEDED
    ]
    assert succeeded.data == {"attempt": 1, "result_evidence_error": "KeyError"}


async def test_committed_action_with_a_new_payload_conflicts(
    store: SqliteStore, clock: FakeClock
) -> None:
    await run(store, clock, Recorder())
    with pytest.raises(PayloadConflictError):
        await run(store, clock, Recorder(), payload={**PAYLOAD, "phone": "+1555"})


async def test_definitive_failure_marks_failed_with_redacted_error(
    store: SqliteStore, clock: FakeClock
) -> None:
    execute = Recorder(DefinitiveFailure(f"invalid phone {PHONE}"))
    result = await run(store, clock, execute)

    assert result.status is Status.FAILED
    assert result.agent_message == MESSAGES.failed
    row = await store.get(result.action_id)
    assert row.status is Status.FAILED
    assert row.last_error is not None
    assert PHONE not in row.last_error
    assert REDACTED in row.last_error
    events = await store.events(result.action_id)
    assert PHONE not in str([event.data for event in events])


class ReadTimeout(Exception):
    """Like httpx's: raised with an empty message."""


async def test_an_error_with_an_empty_message_is_stored_as_its_type(
    store: SqliteStore, clock: FakeClock
) -> None:
    result = await run(store, clock, Recorder(ReadTimeout("")))

    row = await store.get(result.action_id)
    assert row.last_error == "ReadTimeout"
    [errored] = [
        e
        for e in await store.events(result.action_id)
        if e.type is EventType.ATTEMPT_ERRORED
    ]
    assert errored.data["message"] == "ReadTimeout"
    assert describe_event("attempt_errored", errored.data) == (
        "Attempt errored: ReadTimeout (outcome unclear)"
    )


async def test_classifier_can_mark_an_error_definitive(
    store: SqliteStore, clock: FakeClock
) -> None:
    action = spec(classify_error=lambda error: "definitive")
    result = await run(store, clock, Recorder(ValueError("bad")), action)
    assert result.status is Status.FAILED


async def test_broken_classifier_falls_back_to_ambiguous(
    store: SqliteStore, clock: FakeClock
) -> None:
    def broken(error: BaseException) -> None:
        raise RuntimeError("classifier bug")

    action = spec(classify_error=broken)
    result = await run(store, clock, Recorder(ValueError("bad")), action)
    assert result.status is Status.UNKNOWN


async def test_unclear_error_without_probe_stays_unknown_and_needs_human(
    store: SqliteStore, clock: FakeClock
) -> None:
    execute = Recorder(TimeoutError())
    result = await run(store, clock, execute)

    assert result.status is Status.UNKNOWN
    # Nothing will verify it automatically, so the agent isn't told it will be.
    assert result.agent_message == MESSAGES.needs_human
    assert result.needs_human
    assert "needs_human" in await event_types(store, result.action_id)
    assert clock.slept == []


async def test_unknown_action_is_never_executed_again(
    store: SqliteStore, clock: FakeClock
) -> None:
    await run(store, clock, Recorder(TimeoutError()))
    execute = Recorder()
    result = await run(store, clock, execute)
    assert execute.calls == 0
    assert result.status is Status.UNKNOWN
    assert result.needs_human


async def test_unclear_error_then_probe_found_commits_after_visibility_delay(
    store: SqliteStore, clock: FakeClock
) -> None:
    probe = Probe(ProbeResult.not_found(), ProbeResult.found("c_9", {"id": "c_9"}))
    execute = Recorder(TimeoutError())
    result = await run(store, clock, execute, spec(probe=probe))

    assert execute.calls == 1
    assert result.status is Status.COMMITTED
    assert result.external_ref == "c_9"
    assert result.value is None
    assert sum(clock.slept) == pytest.approx(5.0, abs=0.5)
    row = await store.get(result.action_id)
    assert row.resolved_by == "probe"
    assert row.evidence is not None


async def test_the_wait_starts_when_the_call_ends(
    store: SqliteStore, clock: FakeClock
) -> None:
    async def slow_then_time_out(ctx: Context) -> object:
        await clock.sleep(3.0)  # the write may land at any point in these 3s
        raise TimeoutError()

    probe = Probe(ProbeResult.not_found(), ProbeResult.found("c_9"))
    result = await run(store, clock, slow_then_time_out, spec(probe=probe))
    assert result.status is Status.COMMITTED
    assert clock.slept == [3.0, pytest.approx(5.0)]


async def test_a_wall_clock_step_during_the_call_does_not_shorten_the_wait(
    store: SqliteStore, clock: FakeClock
) -> None:
    async def save_then_time_out(ctx: Context) -> object:
        clock.current += timedelta(seconds=60)  # e.g. NTP steps the clock
        raise TimeoutError()

    probe = Probe(ProbeResult.not_found(), ProbeResult.found("c_9"))
    result = await run(store, clock, save_then_time_out, spec(probe=probe))
    assert result.status is Status.COMMITTED
    assert clock.slept == [pytest.approx(5.0)]


async def unknown_from_an_earlier_process(store: SqliteStore) -> None:
    """Leave the action UNKNOWN: the probe after its timeout couldn't run."""
    probe = Probe(ProbeResult.not_found(), ConnectionError("down"))
    result = await run(store, FakeClock(), Recorder(TimeoutError()), spec(probe=probe))
    assert result.status is Status.UNKNOWN


@pytest.mark.parametrize(
    "offset_seconds",
    [86_400, -86_400, -3_600],
    ids=[
        "stored-time-a-day-ago",
        "stored-time-a-day-ahead",
        "stored-time-an-hour-ahead",
    ],
)
async def test_a_resumed_action_waits_the_full_delay_from_resume(
    store: SqliteStore, offset_seconds: float
) -> None:
    await unknown_from_an_earlier_process(store)
    resumed = FakeClock(offset_seconds=offset_seconds)
    probe = Probe(ProbeResult.found("c_9"))
    execute = Recorder()
    result = await run(store, resumed, execute, spec(probe=probe))
    assert result.status is Status.COMMITTED
    assert execute.calls == 0
    assert resumed.slept == [5.0]


async def test_probe_not_found_retries_once_then_commits(
    store: SqliteStore, clock: FakeClock
) -> None:
    probe = Probe(ProbeResult.not_found())
    execute = Recorder(TimeoutError(), {"id": "c_2"})
    result = await run(store, clock, execute, spec(probe=probe))

    assert execute.calls == 2
    assert result.status is Status.COMMITTED
    assert result.attempts == 2
    assert [ctx.attempt for ctx in execute.contexts] == [1, 2]


async def test_probe_not_found_without_retries_left_is_failed(
    store: SqliteStore, clock: FakeClock
) -> None:
    probe = Probe(ProbeResult.not_found())
    action = spec(probe=probe, auto_retry_after_not_found=0)
    execute = Recorder(TimeoutError())
    result = await run(store, clock, execute, action)

    assert execute.calls == 1
    assert result.status is Status.FAILED


@pytest.mark.parametrize(
    ("configured", "calls"),
    # By default, two retries after a confirmed not_found: three attempts in all.
    [({}, 3), ({"auto_retry_after_not_found": 1}, 2)],
)
async def test_retries_stop_after_the_configured_number(
    store: SqliteStore, clock: FakeClock, configured: dict[str, int], calls: int
) -> None:
    probe = Probe(ProbeResult.not_found())
    execute = Recorder(TimeoutError())
    result = await run(store, clock, execute, spec(probe=probe, **configured))

    assert execute.calls == calls
    assert result.attempts == calls
    assert result.status is Status.FAILED


async def test_ambiguous_probe_leaves_unknown_and_needs_human(
    store: SqliteStore, clock: FakeClock
) -> None:
    probe = Probe(ProbeResult.not_found(), ProbeResult.ambiguous({"matches": 2}))
    result = await run(store, clock, Recorder(TimeoutError()), spec(probe=probe))

    assert result.status is Status.UNKNOWN
    assert (result.needs_human, result.agent_message) == (True, MESSAGES.needs_human)
    types = await event_types(store, result.action_id)
    assert types[-1] == "needs_human"


async def test_probe_error_keeps_unknown_records_it_and_warns(
    store: SqliteStore, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    probe = Probe(ProbeResult.not_found(), ConnectionError(f"down {PHONE}"))
    result = await run(store, clock, Recorder(TimeoutError()), spec(probe=probe))

    assert result.status is Status.UNKNOWN
    # The next run probes again, so this isn't (yet) a case for a human.
    assert (result.needs_human, result.agent_message) == (False, MESSAGES.unknown)
    (warning,) = [r for r in caplog.records if "probe for" in r.getMessage()]
    assert warning.levelname == "WARNING"
    assert result.action_id in warning.getMessage()
    assert "ConnectionError" in warning.getMessage()
    assert PHONE not in caplog.text
    assert (await store.get(result.action_id)).status is Status.UNKNOWN
    events = await work_events(store, result.action_id)
    assert events[-1].type is EventType.PROBE_RUN
    assert PHONE not in str(events[-1].data)


async def test_probe_returning_wrong_type_counts_as_probe_error(
    store: SqliteStore, clock: FakeClock
) -> None:
    probe = Probe(ProbeResult.not_found(), "found")
    result = await run(store, clock, Recorder(TimeoutError()), spec(probe=probe))
    assert result.status is Status.UNKNOWN
    events = await work_events(store, result.action_id)
    assert events[-1].data == {
        "error_type": "TypeError",
        "message": "TypeError: probe must return ProbeResult, got str",
    }


async def test_a_probe_without_ctx_is_called_without_it(
    store: SqliteStore, clock: FakeClock
) -> None:
    seen: list[object] = []

    def probe(payload: object) -> ProbeResult:
        seen.append(payload)
        return ProbeResult.not_found() if len(seen) == 1 else ProbeResult.found("c_1")

    result = await run(store, clock, Recorder(TimeoutError()), spec(probe=probe))
    assert result.status is Status.COMMITTED
    assert seen == [PAYLOAD, PAYLOAD]


async def test_a_probe_with_keyword_only_ctx_gets_the_context(
    store: SqliteStore, clock: FakeClock
) -> None:
    contexts: list[Context] = []

    async def probe(payload: object, *, ctx: Context) -> ProbeResult:
        contexts.append(ctx)
        return ProbeResult.found("c_1")

    result = await run(store, clock, Recorder(), spec(probe=probe))
    assert result.status is Status.COMMITTED
    assert [ctx.action_id for ctx in contexts] == [result.action_id]


async def test_guard_found_commits_without_executing(
    store: SqliteStore, clock: FakeClock
) -> None:
    execute = Recorder()
    result = await run(
        store, clock, execute, spec(probe=Probe(ProbeResult.found("c_0")))
    )
    assert execute.calls == 0
    assert result.status is Status.COMMITTED
    assert result.external_ref == "c_0"
    assert result.attempts == 0


async def test_guard_ambiguous_marks_unknown_without_executing(
    store: SqliteStore, clock: FakeClock
) -> None:
    execute = Recorder()
    result = await run(
        store, clock, execute, spec(probe=Probe(ProbeResult.ambiguous()))
    )
    assert execute.calls == 0
    assert result.status is Status.UNKNOWN
    assert result.needs_human
    assert "needs_human" in await event_types(store, result.action_id)


async def test_guard_error_reports_unknown_and_leaves_row_pending(
    store: SqliteStore, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    execute = Recorder()
    result = await run(
        store, clock, execute, spec(probe=Probe(ConnectionError("down")))
    )
    assert execute.calls == 0
    assert result.status is Status.UNKNOWN
    assert (await store.get(result.action_id)).status is Status.PENDING
    assert (await event_types(store, result.action_id))[-1] == "guard_checked"
    assert "raised ConnectionError" in caplog.text
    assert not result.needs_human


async def start_elsewhere(store: SqliteStore, clock: FakeClock, owner: str) -> str:
    """Put the action IN_FLIGHT under another worker's lease."""
    row = await record_intent(
        store,
        action_type="crm.create_contact",
        connector="crm",
        keys={"email": "carlos@example.com"},
        payload={"payload": PAYLOAD},
        mode=Mode.ENFORCE,
        sensitive_fields=("phone",),
    )
    await store.acquire_leases(row.action_id, (), owner, 30.0)
    await apply_trigger(
        store,
        row.action_id,
        Status.PENDING,
        Trigger.EXECUTE_STARTED,
        ActionPatch(increment_attempts=True),
        owner=owner,
    )
    return row.action_id


async def test_action_running_elsewhere_reports_in_progress_and_is_untouched(
    store: SqliteStore, clock: FakeClock
) -> None:
    action_id = await start_elsewhere(store, clock, "other-worker")
    before = await store.events(action_id)
    execute = Recorder()

    result = await run(store, clock, execute)

    assert execute.calls == 0
    assert result.status is Status.UNKNOWN
    assert result.agent_message == MESSAGES.in_progress
    assert await store.events(action_id) == before


async def test_orphaned_in_flight_action_is_recovered_then_probed(
    store: SqliteStore, clock: FakeClock
) -> None:
    action_id = await start_elsewhere(store, clock, "crashed-worker")
    clock.current += timedelta(seconds=31)
    execute = Recorder()
    probe = Probe(ProbeResult.found("c_7"))

    result = await run(store, clock, execute, spec(probe=probe))

    assert execute.calls == 0
    assert result.status is Status.COMMITTED
    assert result.external_ref == "c_7"
    changes = [
        e.data
        for e in await store.events(action_id)
        if e.type is EventType.STATUS_CHANGED
    ]
    assert {"from": "IN_FLIGHT", "to": "UNKNOWN", "reason": "lease_expired"} in changes


async def test_failed_action_is_retried_on_the_next_run(
    store: SqliteStore, clock: FakeClock
) -> None:
    await run(store, clock, Recorder(DefinitiveFailure("rejected")))
    execute = Recorder()
    result = await run(store, clock, execute)

    assert execute.calls == 1
    assert result.status is Status.COMMITTED
    assert result.attempts == 2
    changes = [
        event.data
        for event in await store.events(result.action_id)
        if event.type is EventType.STATUS_CHANGED
    ]
    assert {"from": "FAILED", "to": "IN_FLIGHT"} in changes


async def test_failed_action_can_be_retried_with_a_corrected_payload(
    store: SqliteStore, clock: FakeClock
) -> None:
    await run(store, clock, Recorder(DefinitiveFailure("bad phone")))
    corrected = {**PAYLOAD, "phone": "+5511888880000"}

    result = await run(store, clock, Recorder(), payload=corrected)

    assert result.status is Status.COMMITTED
    assert "payload_replaced" in await event_types(store, result.action_id)


async def test_cancellation_during_execute_marks_unknown_and_propagates(
    store: SqliteStore, clock: FakeClock
) -> None:
    with pytest.raises(asyncio.CancelledError):
        await run(store, clock, Recorder(asyncio.CancelledError()))
    rows = await store.list(ListFilter())
    assert [row.status for row in rows] == [Status.UNKNOWN]


async def test_broken_external_ref_still_commits(
    store: SqliteStore, clock: FakeClock
) -> None:
    def broken(value: object) -> str:
        raise KeyError("id")

    result = await run(store, clock, Recorder({"x": 1}), spec(external_ref=broken))

    assert result.status is Status.COMMITTED
    assert result.external_ref is None
    events = await store.events(result.action_id)
    succeeded = [e for e in events if e.type is EventType.ATTEMPT_SUCCEEDED]
    assert succeeded[0].data == {"attempt": 1, "external_ref_error": "KeyError"}


async def test_context_describes_the_attempt(
    store: SqliteStore, clock: FakeClock
) -> None:
    execute = Recorder()
    result = await run(store, clock, execute, spec(time_bucket="day"))

    ctx = execute.contexts[0]
    assert ctx.action_id == ctx.idempotency_key == result.action_id
    assert ctx.attempt == 1
    assert ctx.bucket == clock.now().strftime("%Y-%m-%d")
    assert ctx.last_attempt_at is not None
    assert ctx.window == (ctx.created_at, clock.now())


async def test_unknown_from_guard_is_probed_without_waiting(
    store: SqliteStore, clock: FakeClock
) -> None:
    probe = Probe(ProbeResult.ambiguous(), ProbeResult.found("c_3"))
    execute = Recorder()
    await run(store, clock, execute, spec(probe=probe))

    result = await run(store, clock, execute, spec(probe=probe))

    assert execute.calls == 0
    assert result.status is Status.COMMITTED
    assert clock.slept == []
