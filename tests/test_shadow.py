import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeClock
from hypothesis import given
from hypothesis import strategies as st

import oncer
from oncer.core.context import Context
from oncer.core.ids import derive_lease_key
from oncer.core.ledger import record_intent
from oncer.core.models import (
    EventType,
    ListFilter,
    Mode,
    ShadowIssueFilter,
)
from oncer.core.status import Status
from oncer.store import SqliteStore

PHONE = "+5511999990000"


class Counter:
    def __init__(self, outcome: object) -> None:
        self.outcome = outcome
        self.calls = 0

    async def __call__(self, email: str, phone: str = PHONE) -> object:
        self.calls += 1
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def shadow(
    function: Callable[..., Awaitable[object]],
    store: SqliteStore | None,
    **options: Any,
) -> oncer.Action[object]:
    # Any: tests pass arbitrary option mixes; wrap() validates them at runtime.
    defaults: dict[str, Any] = {
        "type": "crm.create_contact",
        "keys": lambda email, phone=PHONE: {"email": email},
        "mode": "shadow",
        "sensitive_fields": ["phone"],
        "store": store,
    }
    return oncer.wrap(function, **{**defaults, **options})


async def findings(store: SqliteStore) -> list[object]:
    (row,) = await store.list(ListFilter())
    events = await store.events(row.action_id)
    return [e.data["finding"] for e in events if e.type is EventType.SHADOW_FINDING]  # type: ignore[index,call-overload]


async def test_returns_the_exact_object_and_records_the_outcome(
    store: SqliteStore,
) -> None:
    sentinel = {"id": "c_1"}
    function = Counter(sentinel)
    result = await shadow(function, store)("a@b.c")

    assert result is sentinel
    assert function.calls == 1
    (row,) = await store.list(ListFilter())
    assert (row.status, row.mode, row.attempts) == (Status.COMMITTED, Mode.SHADOW, 1)


async def test_raises_the_exact_exception_and_marks_unknown(store: SqliteStore) -> None:
    error = TimeoutError(f"slow {PHONE}")
    function = Counter(error)

    with pytest.raises(TimeoutError) as raised:
        await shadow(function, store)("a@b.c")

    assert raised.value is error
    assert function.calls == 1
    (row,) = await store.list(ListFilter())
    assert row.status is Status.UNKNOWN
    assert row.last_error is not None and PHONE not in row.last_error
    assert row.shadow_findings == {"findings": ["would_mark_unknown"]}
    assert await findings(store) == ["would_mark_unknown"]


class ReadTimeout(Exception):
    """Like httpx's: raised with an empty message."""


async def test_an_error_with_an_empty_message_is_stored_as_its_type(
    store: SqliteStore,
) -> None:
    with pytest.raises(ReadTimeout):
        await shadow(Counter(ReadTimeout("")), store)("a@b.c")

    (row,) = await store.list(ListFilter())
    assert row.last_error == "ReadTimeout"
    [errored] = [
        e
        for e in await store.events(row.action_id)
        if e.type is EventType.ATTEMPT_ERRORED
    ]
    assert errored.data["message"] == "ReadTimeout"


async def test_definitive_failure_marks_failed_and_still_raises(
    store: SqliteStore,
) -> None:
    error = oncer.DefinitiveFailure("rejected")
    with pytest.raises(oncer.DefinitiveFailure):
        await shadow(Counter(error), store)("a@b.c")
    (row,) = await store.list(ListFilter())
    assert row.status is Status.FAILED


async def test_duplicate_still_executes_and_is_reported(store: SqliteStore) -> None:
    function = Counter({"id": "c_1"})
    action = shadow(function, store)
    await action("a@b.c")
    await action("a@b.c")

    assert function.calls == 2
    assert await findings(store) == ["would_block_duplicate"]


async def test_unknown_and_conflicting_payload_are_reported(store: SqliteStore) -> None:
    action = shadow(Counter(TimeoutError()), store)
    with pytest.raises(TimeoutError):
        await action("a@b.c")
    with pytest.raises(TimeoutError):
        await action("a@b.c", phone="+1555")

    assert await findings(store) == [
        "would_mark_unknown",
        "would_raise_payload_conflict",
        "would_resolve_unknown_instead_of_executing",
    ]


async def test_probe_findings_without_blocking(store: SqliteStore) -> None:
    function = Counter("ok")
    result = await shadow(
        function, store, probe=lambda email, phone, ctx: oncer.ProbeResult.found("c_0")
    )("a@b.c")

    assert result == "ok"
    assert function.calls == 1
    assert await findings(store) == ["probe_found_existing", "would_block_duplicate"]


async def test_probe_ambiguous_and_probe_errors_are_findings(
    store: SqliteStore,
) -> None:
    def broken(email: str, phone: str, ctx: Context) -> oncer.ProbeResult:
        raise ConnectionError("down")

    await shadow(Counter("ok"), store, probe=broken)("a@b.c")
    await shadow(
        Counter("ok"),
        store,
        type="crm.other",
        probe=lambda email, phone, ctx: oncer.ProbeResult.ambiguous(),
    )("a@b.c")

    rows = await store.list(ListFilter())
    found = {row.action_type: row.shadow_findings for row in rows}
    assert found == {
        "crm.create_contact": {"findings": ["guard_probe_failed"]},
        "crm.other": {"findings": ["probe_ambiguous", "would_mark_unknown"]},
    }


async def test_in_flight_rows_are_reported(store: SqliteStore) -> None:
    started: list[str] = []

    async def slow(email: str) -> str:
        started.append(email)
        # Re-enter while this call is IN_FLIGHT.
        if len(started) == 1:
            await action(email)
        return "ok"

    action = shadow(slow, store, keys=lambda email: {"email": email})
    assert await action("a@b.c") == "ok"
    assert len(started) == 2
    assert "would_report_in_progress" in await findings(store)


async def test_store_failure_is_swallowed_and_logged_without_payload(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class BrokenStore(SqliteStore):
        def __init__(self) -> None:
            pass

        async def get_or_create(self, new: object) -> object:  # type: ignore[override]
            raise OSError(f"disk full {PHONE}")

    function = Counter("ok")
    caplog.set_level(logging.WARNING, "oncer")
    result = await shadow(function, BrokenStore())("a@b.c")

    assert result == "ok"
    assert function.calls == 1
    assert "OSError" in caplog.text
    assert PHONE not in caplog.text


async def test_bad_keys_still_call_the_function_with_a_placeholder_ctx(
    store: SqliteStore, caplog: pytest.LogCaptureFixture
) -> None:
    seen: list[Context] = []

    async def function(email: str, ctx: Context) -> str:
        seen.append(ctx)
        # Reading ctx must work exactly as it would with valid keys.
        return f"{ctx.idempotency_key}:{ctx.attempt}"

    caplog.set_level(logging.WARNING, "oncer")
    action = shadow(function, store, keys=lambda email: {"email": email})
    first = await action("")
    second = await action("  ")

    assert [ctx.keys_valid for ctx in seen] == [False, False]
    assert all(ctx.action_id.startswith("unkeyed_") for ctx in seen)
    assert seen[0].action_id != seen[1].action_id
    assert first == f"{seen[0].action_id}:0"
    assert second == f"{seen[1].action_id}:0"
    assert "InvalidBusinessKeysError" in caplog.text
    assert await store.list(ListFilter()) == []
    issues = await store.shadow_issues(ShadowIssueFilter())
    assert [(i.action_type, i.issue, i.error_type) for i in issues] == [
        ("crm.create_contact", "invalid_business_keys", "InvalidBusinessKeysError"),
    ] * 2


async def test_bad_keys_with_a_broken_store_still_call_the_function(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # No store passed, so the configured one is used; it can't be opened.
    oncer.configure(store=f"sqlite:///{tmp_path / 'missing' / 'x.db'}")
    function = Counter("ok")
    caplog.set_level(logging.WARNING, "oncer")
    try:
        assert await shadow(function, None, keys=lambda email: {"e": ""})("a") == "ok"
    finally:
        oncer.configure()
    assert function.calls == 1
    assert "recording the invalid-keys issue" in caplog.text


async def test_ctx_is_passed_when_declared(store: SqliteStore) -> None:
    seen: list[Context | None] = []

    async def function(email: str, ctx: Context) -> str:
        seen.append(ctx)
        return "ok"

    await shadow(function, store, keys=lambda email: {"email": email})("a@b.c")
    (row,) = await store.list(ListFilter())
    assert seen[0] is not None and seen[0].action_id == row.action_id


outcomes = st.one_of(
    st.integers(),
    st.text(),
    st.none(),
    st.sampled_from([ValueError, TimeoutError, KeyError, oncer.DefinitiveFailure]).map(
        lambda kind: kind("boom")
    ),
)


@given(
    outcome=outcomes,
    email=st.sampled_from(["a@b.c", "x@y.z", ""]),
    probe_kind=st.sampled_from([None, "found", "not_found", "ambiguous", "error"]),
    store_broken=st.booleans(),
    resource_held=st.booleans(),
)
def test_shadow_matches_the_unwrapped_call(
    tmp_path_factory: pytest.TempPathFactory,
    outcome: object,
    email: str,
    probe_kind: str | None,
    store_broken: bool,
    resource_held: bool,
) -> None:
    def probe(email: str, phone: str, ctx: Context) -> oncer.ProbeResult:
        if probe_kind == "error":
            raise ConnectionError("down")
        return oncer.ProbeResult(kind=probe_kind)

    async def scenario() -> None:
        baseline = Counter(outcome)
        try:
            expected: object = await baseline(email)
        except Exception as error:
            expected = error

        path = tmp_path_factory.mktemp("shadow") / "oncer.db"
        store = await SqliteStore.open(path)
        if resource_held:
            await hold_shared_resource(store, "acct:shared")
        if store_broken:
            await store.close()
        try:
            wrapped = Counter(outcome)
            options: dict[str, Any] = {
                "lease_keys": lambda email, phone=PHONE: ["acct:shared"]
            }
            if probe_kind is not None:
                options["probe"] = probe
            try:
                actual: object = await shadow(wrapped, store, **options)(email)
            except Exception as error:
                actual = error
        finally:
            await store.close()

        assert actual is expected
        assert wrapped.calls == baseline.calls == 1

    asyncio.run(scenario())


async def hold_shared_resource(store: SqliteStore, raw_key: str) -> None:
    """Another worker, on another action, holds a shared resource."""
    holder = await record_intent(
        store,
        action_type="crm.holder",
        connector="crm",
        keys={"id": "holder"},
        payload={},
        mode=Mode.ENFORCE,
        sensitive_fields=(),
    )
    await store.acquire_leases(
        holder.action_id,
        (derive_lease_key(raw_key),),
        "other-worker",
        30.0,
    )


class FlakyStore(SqliteStore):
    """A real store that fails chosen operations on demand."""

    fail_transition_number: int | None = None
    fail_events = False
    transitions = 0

    async def transition(self, *args: object, **kwargs: object) -> object:  # type: ignore[override]
        self.transitions += 1
        if self.transitions == self.fail_transition_number:
            raise OSError("store hiccup")
        return await super().transition(*args, **kwargs)  # type: ignore[arg-type]

    async def append_event(self, event: object) -> None:
        if self.fail_events:
            raise OSError("store hiccup")
        await super().append_event(event)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("failing", "expected_status"),
    [
        ({"fail_transition_number": 1}, Status.PENDING),
        ({"fail_transition_number": 2}, Status.IN_FLIGHT),
        ({"fail_events": True}, Status.UNKNOWN),
    ],
)
async def test_store_failures_mid_call_are_swallowed(
    db_path: Path,
    caplog: pytest.LogCaptureFixture,
    failing: dict[str, object],
    expected_status: Status,
) -> None:
    store = await FlakyStore.open(db_path)
    for name, value in failing.items():
        setattr(store, name, value)
    error = TimeoutError("slow")
    function = Counter(error)
    caplog.set_level(logging.WARNING, "oncer")
    try:
        with pytest.raises(TimeoutError) as raised:
            await shadow(function, store)("a@b.c")
        (row,) = await store.list(ListFilter())
    finally:
        await store.close()

    assert raised.value is error
    assert function.calls == 1
    assert row.status is expected_status
    assert "OSError" in caplog.text


async def test_busy_shared_resource_never_waits_or_blocks(store: SqliteStore) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(email: str, phone: str = PHONE) -> str:
        started.set()
        await release.wait()
        return "first"

    holder = shadow(slow, store, lease_keys=lambda email, phone=PHONE: ["acct:1"])
    first = asyncio.create_task(holder("a@b.c"))
    await started.wait()

    function = Counter("second")
    other = shadow(
        function,
        store,
        type="crm.other",
        lease_keys=lambda email, phone=PHONE: ["acct:1"],
        lease_wait=60,
    )
    loop = asyncio.get_running_loop()
    began = loop.time()
    assert await other("x@y.z") == "second"
    assert loop.time() - began < 1.0
    assert function.calls == 1
    release.set()
    assert await first == "first"
    rows = {row.action_type: row for row in await store.list(ListFilter())}
    events = await store.events(rows["crm.other"].action_id)
    found = [e.data for e in events if e.type is EventType.SHADOW_FINDING]
    assert found == [{"finding": "would_wait_for_lease"}]


async def test_action_lease_held_elsewhere_is_reported_not_waited_on(
    store: SqliteStore,
) -> None:
    action = shadow(Counter(TimeoutError()), store)
    with pytest.raises(TimeoutError):
        await action("a@b.c")
    (row,) = await store.list(ListFilter())
    await store.acquire_leases(row.action_id, (), "w", 30.0)
    before = await store.get(row.action_id)

    error = TimeoutError("again")
    function = Counter(error)
    with pytest.raises(TimeoutError) as raised:
        await shadow(function, store)("a@b.c")

    assert raised.value is error
    assert function.calls == 1
    after = await store.get(row.action_id)
    assert (after.status, after.attempts) == (before.status, before.attempts)
    assert "would_report_in_progress" in await findings(store)


async def test_invalid_lease_keys_are_logged_and_the_call_runs(
    store: SqliteStore, caplog: pytest.LogCaptureFixture
) -> None:
    function = Counter("ok")
    caplog.set_level(logging.WARNING, "oncer")
    action = shadow(function, store, lease_keys=lambda email, phone=PHONE: [""])
    assert await action("a@b.c") == "ok"
    assert function.calls == 1
    assert "InvalidLeaseKeysError" in caplog.text
    (row,) = await store.list(ListFilter())
    assert row.status is Status.COMMITTED


async def test_lease_lost_mid_call_keeps_the_result_and_records_it(
    store: SqliteStore, clock: FakeClock
) -> None:
    async def recovered_mid_call(email: str, phone: str = PHONE) -> str:
        # Simulates a stall long enough for recovery to take the action away.
        clock.current += timedelta(minutes=5)
        await store.recover_expired()
        return "ok"

    assert await shadow(recovered_mid_call, store)("a@b.c") == "ok"
    (row,) = await store.list(ListFilter())
    assert row.status is Status.UNKNOWN
    events = await store.events(row.action_id)
    assert [e.data for e in events if e.type is EventType.LEASE_LOST] == [
        {"outcome": "succeeded"}
    ]


async def test_records_the_external_ref_and_returns_the_same_object(
    store: SqliteStore,
) -> None:
    created = {"id": 42, "phone": PHONE}
    snapshot = dict(created)
    counter = Counter(created)
    action = shadow(counter, store, external_ref=lambda result: result["id"])

    returned = await action("ana@example.com")

    assert returned is created and created == snapshot  # read, never changed
    assert counter.calls == 1
    (row,) = await store.list(ListFilter())
    assert (row.status, row.external_ref) == (Status.COMMITTED, "42")


async def test_a_broken_external_ref_still_returns_the_result(
    store: SqliteStore, caplog: pytest.LogCaptureFixture
) -> None:
    created = {"phone": PHONE}
    counter = Counter(created)

    def missing(result: object) -> str:
        raise KeyError(PHONE)

    returned = await shadow(counter, store, external_ref=missing)("ana@example.com")

    assert returned is created and counter.calls == 1
    (row,) = await store.list(ListFilter())
    assert (row.status, row.external_ref) == (Status.COMMITTED, None)
    events = await store.events(row.action_id)
    succeeded = [e for e in events if e.type is EventType.ATTEMPT_SUCCEEDED]
    assert succeeded[0].data == {"attempt": 1, "external_ref_error": "KeyError"}
    assert PHONE not in caplog.text
