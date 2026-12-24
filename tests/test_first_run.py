"""What a first-time user meets: no configure(), no probe, resolve(), run()."""

import asyncio
import logging
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fakes import FakeClock
from pydantic import BaseModel
from secret_samples import SECRETS

import oncer
from oncer import config
from oncer.core.ledger import apply_trigger, record_intent
from oncer.core.models import ActionPatch, EventType, Mode
from oncer.core.status import Status, Trigger
from oncer.store import SqliteStore


class Contact(BaseModel):
    email: str


ANA = Contact(email="ana@example.com")


@pytest.fixture(autouse=True)
def reset_config(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("ONCER_STORE", raising=False)
    monkeypatch.delenv("ONCER_MODE", raising=False)
    yield
    oncer.configure()


class FlakyCrm:
    """Saves, then (while `drop` is set) loses the response."""

    def __init__(self, drop: bool = True) -> None:
        self.records: list[str] = []
        self.drop = drop

    async def create(self, contact: Contact) -> str:
        self.records.append(contact.email)
        if self.drop:
            raise TimeoutError("no response")
        return f"c_{len(self.records)}"


def guarded(
    crm: FlakyCrm,
    store: SqliteStore,
    *,
    probe: Callable[[Contact], oncer.ProbeResult] | None = None,
    mode: str | None = None,
) -> oncer.Action[str]:
    return oncer.wrap(
        crm.create,
        type="crm.create_contact",
        keys=lambda contact: {"email": contact.email},
        probe=probe,
        visibility_delay=0,
        mode=mode,
        store=store,
    )


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fresh working directory, as its resolved absolute path."""
    monkeypatch.chdir(tmp_path)
    return tmp_path.resolve()


# Defaults that just work


async def test_no_configure_creates_oncer_db_in_the_working_directory_and_says_so(
    workdir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    oncer.configure()
    crm = FlakyCrm(drop=False)
    action = oncer.wrap(
        crm.create, type="crm.create_contact", keys=lambda c: {"email": c.email}
    )

    result = await action.run(ANA)
    await config.close_current_store()

    assert result.status is oncer.Status.COMMITTED
    assert (workdir / "oncer.db").exists()
    created = [r for r in caplog.records if "created a new ledger" in r.message]
    assert len(created) == 1
    assert created[0].levelno == logging.WARNING
    assert str(workdir / "oncer.db") in created[0].getMessage()
    assert "ONCER_STORE" in created[0].getMessage()

    # Opening the same file again says nothing: only new files are announced.
    caplog.clear()
    oncer.configure()
    await action.run(ANA)
    await config.close_current_store()
    assert "created a new ledger" not in caplog.text


async def test_a_chosen_location_is_announced_without_the_hint(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    oncer.configure(store=f"sqlite:///{tmp_path / 'chosen.db'}")
    await config.current_store()
    await config.close_current_store()
    (record,) = caplog.records
    assert record.getMessage().endswith("chosen.db")


async def test_shadow_mode_is_one_argument(store: SqliteStore) -> None:
    crm = FlakyCrm(drop=False)
    action = guarded(crm, store, mode="shadow")
    assert await action(ANA) == "c_1"  # the function's own result


# No probe: keys still prevent repeats and races; a timeout is never retried


async def test_without_a_probe_repeats_and_races_still_run_once(
    store: SqliteStore,
) -> None:
    crm = FlakyCrm(drop=False)
    action = guarded(crm, store)
    results = await asyncio.gather(*(action.run(ANA) for _ in range(5)))
    again = await action.run(ANA)

    assert crm.records == [ANA.email]
    assert {r.status for r in results} <= {oncer.Status.COMMITTED, oncer.Status.UNKNOWN}
    assert again.status is oncer.Status.COMMITTED


async def test_without_a_probe_a_timeout_needs_a_human_and_is_never_retried(
    store: SqliteStore,
) -> None:
    crm = FlakyCrm()
    action = guarded(crm, store)

    first = await action.run(ANA)
    second = await action.run(ANA)

    for result in (first, second):
        assert result.status is oncer.Status.UNKNOWN
        assert result.needs_human
        assert result.agent_message == oncer.AgentMessages().needs_human
    assert crm.records == [ANA.email]  # no blind retry


async def test_a_probe_without_ctx_works(store: SqliteStore) -> None:
    crm = FlakyCrm()

    def find(contact: Contact) -> oncer.ProbeResult:
        if contact.email in crm.records:
            return oncer.ProbeResult.found("c_1")
        return oncer.ProbeResult.not_found()

    result = await guarded(crm, store, probe=find).run(ANA)
    assert (result.status, result.external_ref) == (oncer.Status.COMMITTED, "c_1")
    assert not result.needs_human


# resolve(): how a person settles an UNKNOWN


async def unknown_action(store: SqliteStore) -> str:
    return (await guarded(FlakyCrm(), store).run(ANA)).action_id


async def test_resolve_committed_settles_it_for_good(store: SqliteStore) -> None:
    action_id = await unknown_action(store)

    status = await oncer.resolve(
        action_id, committed=True, by="jay", note="found it in the CRM", store=store
    )

    assert status is oncer.Status.COMMITTED
    row = await store.get(action_id)
    assert (row.status, row.resolved_by) == (Status.COMMITTED, "human:jay")
    event = (await store.events(action_id))[-2]  # before lease_released
    assert event.type is EventType.HUMAN_RESOLVED
    assert event.data == {
        "by": "jay",
        "outcome": "committed",
        "note": "found it in the CRM",
    }
    crm = FlakyCrm(drop=False)
    again = await guarded(crm, store).run(ANA)
    assert again.status is oncer.Status.COMMITTED
    assert crm.records == []


async def test_resolve_failed_lets_the_next_run_try_again(store: SqliteStore) -> None:
    action_id = await unknown_action(store)
    status = await oncer.resolve(action_id, committed=False, by="jay", store=store)
    assert status is oncer.Status.FAILED

    crm = FlakyCrm(drop=False)
    retried = await guarded(crm, store).run(ANA)
    assert retried.status is oncer.Status.COMMITTED
    assert crm.records == [ANA.email]


async def test_resolve_refuses_what_it_cannot_settle(store: SqliteStore) -> None:
    done = await guarded(FlakyCrm(drop=False), store).run(ANA)
    with pytest.raises(oncer.StatusConflictError, match="expected one of: UNKNOWN"):
        await oncer.resolve(done.action_id, committed=False, by="jay", store=store)
    with pytest.raises(oncer.ActionNotFoundError):
        await oncer.resolve("act_missing", committed=True, by="jay", store=store)
    for name in ("", "  ", "jay\nroot"):
        with pytest.raises(ValueError, match="by must name"):
            await oncer.resolve(done.action_id, committed=True, by=name, store=store)


async def test_resolve_waits_for_a_running_worker_then_settles_a_crashed_one(
    store: SqliteStore, clock: FakeClock
) -> None:
    row = await record_intent(
        store,
        action_type="crm.create_contact",
        connector="crm",
        keys={"email": ANA.email},
        payload={},
        mode=Mode.ENFORCE,
        sensitive_fields=(),
    )
    await store.acquire_leases(row.action_id, (), "worker-1", 30.0)
    await apply_trigger(
        store,
        row.action_id,
        Status.PENDING,
        Trigger.EXECUTE_STARTED,
        ActionPatch(increment_attempts=True),
        owner="worker-1",
    )
    with pytest.raises(oncer.ActionBusyError):
        await oncer.resolve(row.action_id, committed=True, by="jay", store=store)

    clock.current += timedelta(seconds=31)  # the worker died; its lease expires
    status = await oncer.resolve(row.action_id, committed=True, by="jay", store=store)
    assert status is oncer.Status.COMMITTED


async def test_resolve_redacts_secrets_in_the_note(store: SqliteStore) -> None:
    action_id = await unknown_action(store)
    note = f"api key was {SECRETS[2]}"
    await oncer.resolve(action_id, committed=True, by="jay", note=note, store=store)
    events = await store.events(action_id)
    assert SECRETS[2] not in str([event.data for event in events])


async def test_resolve_uses_the_configured_store(tmp_path: Path) -> None:
    oncer.configure(store=f"sqlite:///{tmp_path / 'ledger.db'}")
    action = oncer.wrap(
        FlakyCrm().create, type="crm.create_contact", keys=lambda c: {"email": c.email}
    )
    result = await action.run(ANA)
    assert await oncer.resolve(result.action_id, committed=True, by="jay") is (
        oncer.Status.COMMITTED
    )
    await config.close_current_store()


# run(): a typed result in enforce mode


async def test_run_returns_a_typed_result(store: SqliteStore) -> None:
    result: oncer.OncerResult[str] = await guarded(FlakyCrm(drop=False), store).run(ANA)
    assert (result.status, result.value) == (oncer.Status.COMMITTED, "c_1")


async def test_run_in_shadow_mode_calls_through_and_flags_the_result(
    store: SqliteStore,
) -> None:
    crm = FlakyCrm(drop=False)
    action = guarded(crm, store, mode="shadow")

    first = await action.run(ANA)
    second = await action.run(ANA)  # enforce would block this repeat

    assert crm.records == [ANA.email, ANA.email]
    assert (first.status, first.value, first.shadow) == (Status.COMMITTED, "c_1", True)
    assert (second.value, second.attempts) == ("c_2", 1)
    assert first.action_id == second.action_id
    row = await store.get(first.action_id)
    assert row.mode is Mode.SHADOW
    findings = [
        event.data
        for event in await store.events(first.action_id)
        if event.type is EventType.SHADOW_FINDING
    ]
    assert {"finding": "would_block_duplicate"} in findings


async def test_run_in_shadow_mode_follows_the_configured_mode(
    store: SqliteStore,
) -> None:
    oncer.configure(mode="shadow")
    result = await guarded(FlakyCrm(drop=False), store).run(ANA)
    assert result.shadow
    oncer.configure()
    assert not (await guarded(FlakyCrm(drop=False), store).run(ANA)).shadow


async def test_run_in_shadow_mode_raises_what_the_function_raises(
    store: SqliteStore,
) -> None:
    crm = FlakyCrm(drop=True)
    with pytest.raises(TimeoutError, match="no response"):
        await guarded(crm, store, mode="shadow").run(ANA)
    assert crm.records == [ANA.email]


async def test_run_in_shadow_mode_with_bad_keys_uses_the_placeholder_id(
    store: SqliteStore,
) -> None:
    def broken_keys(contact: Contact) -> dict[str, object]:
        raise ValueError("no email")

    action = oncer.wrap(
        FlakyCrm(drop=False).create,
        type="crm.create_contact",
        keys=broken_keys,
        mode="shadow",
        store=store,
    )
    result = await action.run(ANA)
    assert result.action_id.startswith("unkeyed_")
    assert (result.value, result.shadow) == ("c_1", True)


def test_run_sync_in_shadow_mode_returns_a_flagged_result(tmp_path: Path) -> None:
    oncer.configure(store=f"sqlite:///{tmp_path / 'ledger.db'}", mode="shadow")
    crm = FlakyCrm(drop=False)
    action = oncer.wrap(
        crm.create, type="crm.create_contact", keys=lambda c: {"email": c.email}
    )
    result = action.run_sync(ANA)
    assert (result.status, result.value, result.shadow) == (
        Status.COMMITTED,
        "c_1",
        True,
    )
    # oncer.sync.wrap stays a direct call: shadow mode returns the raw value.
    plain = oncer.sync.wrap(
        crm.create, type="crm.create_contact", keys=lambda c: {"email": c.email}
    )
    assert plain(ANA) == "c_2"
    oncer.sync.close()


async def test_resolve_can_record_which_record_it_was(store: SqliteStore) -> None:
    action_id = await unknown_action(store)

    await oncer.resolve(
        action_id, committed=True, by="jay", store=store, external_ref=" c_9 "
    )

    row = await store.get(action_id)
    assert (row.status, row.external_ref) == (Status.COMMITTED, "c_9")
    event = (await store.events(action_id))[-2]
    assert event.data == {
        "by": "jay",
        "outcome": "committed",
        "note": None,
        "external_ref": "c_9",
    }


@pytest.mark.parametrize(
    ("committed", "ref", "message"),
    [
        (False, "c_9", "a failed action produced none"),
        (True, "  ", "external_ref must name the record"),
        (True, "c_9\nc_10", "external_ref must name the record"),
    ],
)
async def test_resolve_refuses_a_ref_that_cannot_be_right(
    store: SqliteStore, committed: bool, ref: str, message: str
) -> None:
    action_id = await unknown_action(store)
    with pytest.raises(ValueError, match=message):
        await oncer.resolve(
            action_id, committed=committed, by="jay", store=store, external_ref=ref
        )
    assert (await store.get(action_id)).status is Status.UNKNOWN
