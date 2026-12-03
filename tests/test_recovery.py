import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

import oncer
from oncer import config
from oncer.core.ledger import apply_trigger, record_intent
from oncer.core.models import ActionPatch, Mode
from oncer.core.status import Status, Trigger
from oncer.store import SqliteStore


@pytest.fixture(autouse=True)
def reset_config() -> Iterator[None]:
    yield
    oncer.configure()


async def stuck_action(store: SqliteStore, email: str = "a@b.c") -> str:
    """An action left IN_FLIGHT with no lease, as a crashed worker leaves it."""
    row = await record_intent(
        store,
        action_type="crm.create",
        connector="crm",
        keys={"email": email},
        payload={},
        mode=Mode.ENFORCE,
        sensitive_fields=(),
    )
    await apply_trigger(
        store, row.action_id, Status.PENDING, Trigger.EXECUTE_STARTED, ActionPatch()
    )
    return row.action_id


async def test_startup_sweep_recovers_and_logs_one_line(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "s.db"
    async with await SqliteStore.open(path) as store:
        first = await stuck_action(store, "a@b.c")
        second = await stuck_action(store, "x@y.z")
    oncer.configure(store=f"sqlite:///{path}")
    caplog.set_level(logging.WARNING, "oncer")

    opened = await config.current_store()

    assert (await opened.get(first)).status is Status.UNKNOWN
    assert (await opened.get(second)).status is Status.UNKNOWN
    assert [r.getMessage() for r in caplog.records] == [
        "oncer: recovered 2 stuck actions"
    ]
    await config.close_current_store()


async def test_startup_sweep_is_silent_when_nothing_is_stuck(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "q.db").touch()  # an existing ledger: no "created" line
    oncer.configure(store=f"sqlite:///{tmp_path / 'q.db'}")
    caplog.set_level(logging.DEBUG, "oncer")
    await config.current_store()
    await config.close_current_store()
    assert caplog.records == []


async def test_recover_on_an_explicit_store(
    store: SqliteStore, caplog: pytest.LogCaptureFixture
) -> None:
    action_id = await stuck_action(store)
    caplog.set_level(logging.WARNING, "oncer")
    assert await oncer.recover(store) == [action_id]
    assert "recovered 1 stuck action" in caplog.text
    assert await oncer.recover(store) == []


async def test_recover_uses_the_configured_store(store: SqliteStore) -> None:
    action_id = await stuck_action(store)
    oncer.configure(store=store)
    assert await oncer.recover() == [action_id]


async def test_failed_startup_sweep_closes_the_store_and_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[bool] = []
    close = SqliteStore.close

    async def broken_recover(self: SqliteStore) -> list[str]:
        raise OSError("disk gone")

    async def tracking_close(self: SqliteStore) -> None:
        closed.append(True)
        await close(self)

    monkeypatch.setattr(SqliteStore, "recover_expired", broken_recover)
    monkeypatch.setattr(SqliteStore, "close", tracking_close)
    oncer.configure(store=f"sqlite:///{tmp_path / 'b.db'}")

    with pytest.raises(OSError):
        await config.current_store()
    assert closed == [True]
