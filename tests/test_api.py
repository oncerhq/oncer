import asyncio
import json
import logging
import sqlite3
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

import oncer
from oncer import config
from oncer.store import SqliteStore, StoreError

PHONE = "+5511999990000"


class Contact(BaseModel):
    email: str
    phone: str


@pytest.fixture(autouse=True)
def reset_config(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("ONCER_STORE", raising=False)
    monkeypatch.delenv("ONCER_MODE", raising=False)
    yield
    oncer.configure()


def test_public_api_has_no_top_level_run() -> None:
    assert not hasattr(oncer, "run")
    assert {"action", "wrap", "configure", "OncerResult", "DefinitiveFailure"} <= set(
        oncer.__all__
    )


async def test_decorated_async_action_runs_once(store: SqliteStore) -> None:
    calls: list[Contact] = []

    @oncer.action(
        type="crm.create_contact",
        keys=lambda contact: {"email": contact.email},
        external_ref=lambda value: value["id"],
        sensitive_fields=["phone"],
        store=store,
    )
    async def create_contact(contact: Contact) -> dict[str, str]:
        calls.append(contact)
        return {"id": "c_1", "phone": contact.phone}

    contact = Contact(email="a@b.c", phone=PHONE)
    first = await create_contact(contact)
    second = await create_contact(contact)

    assert len(calls) == 1
    assert isinstance(first, oncer.OncerResult)
    assert first.status is oncer.Status.COMMITTED
    assert first.value == {"id": "c_1", "phone": PHONE}
    assert PHONE not in first.model_dump_json()
    assert isinstance(second, oncer.OncerResult)
    assert (second.value, second.external_ref) == (None, "c_1")
    assert create_contact.__name__ == "create_contact"
    assert create_contact.spec.connector == "crm"


async def test_sync_function_runs_in_a_thread(store: SqliteStore) -> None:
    def send(to: str) -> str:
        return f"sent {to}"

    action = oncer.wrap(
        send, type="email.send", keys=lambda to: {"to": to}, store=store
    )
    result = await action("a@b.c")
    assert isinstance(result, oncer.OncerResult)
    assert result.value == "sent a@b.c"


async def test_ctx_is_injected_and_hidden_from_the_signature(
    store: SqliteStore,
) -> None:
    seen: list[oncer.Context] = []

    async def charge(order: str, ctx: oncer.Context) -> str:
        seen.append(ctx)
        return ctx.idempotency_key

    action = oncer.wrap(
        charge, type="stripe.charge", keys=lambda order: {"order": order}, store=store
    )
    result = await action("o_1")
    assert isinstance(result, oncer.OncerResult)
    assert result.value == result.action_id == seen[0].action_id
    with pytest.raises(TypeError):
        await action("o_1", ctx=None)


@pytest.fixture
async def configured_store(store_url: str) -> AsyncIterator[None]:
    """Configure each backend's store by URL, as an application would."""
    oncer.configure(store=store_url)
    yield
    await config.close_current_store()


@pytest.mark.usefixtures("configured_store")
async def test_callers_losing_to_a_running_action_get_the_in_progress_message() -> None:
    body_runs = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def create(email: str) -> str:
        nonlocal body_runs
        body_runs += 1
        started.set()
        await release.wait()
        return "ok"

    action = oncer.wrap(create, type="crm.create", keys=lambda email: {"e": email})
    winner = asyncio.create_task(action("a@b.c"))
    await started.wait()

    losers = await asyncio.gather(*(action("a@b.c") for _ in range(19)))
    release.set()
    won = await winner

    assert body_runs == 1
    messages = oncer.AgentMessages()
    for loser in losers:
        assert isinstance(loser, oncer.OncerResult)
        assert loser.status is oncer.Status.UNKNOWN
        assert loser.agent_message == messages.in_progress
    assert isinstance(won, oncer.OncerResult)
    assert won.status is oncer.Status.COMMITTED


@pytest.mark.usefixtures("configured_store")
async def test_twenty_simultaneous_calls_run_the_body_once() -> None:
    body_runs = 0

    async def create(email: str) -> str:
        nonlocal body_runs
        body_runs += 1
        await asyncio.sleep(0.01)
        return "ok"

    action = oncer.wrap(create, type="crm.create", keys=lambda email: {"e": email})
    results = await asyncio.gather(*(action("a@b.c") for _ in range(20)))

    assert body_runs == 1
    in_progress = oncer.AgentMessages().in_progress
    for result in results:
        assert isinstance(result, oncer.OncerResult)
        assert result.status is oncer.Status.COMMITTED or (
            result.status is oncer.Status.UNKNOWN
            and result.agent_message == in_progress
        )


async def test_secrets_never_reach_results_events_or_disk(
    store: SqliteStore, db_path: Path
) -> None:
    async def create(contact: Contact, api_token: str) -> dict[str, str]:
        raise TimeoutError(f"timeout for {contact.phone} with {api_token}")

    action = oncer.wrap(
        create,
        type="crm.create",
        keys=lambda contact, api_token: {"email": contact.email},
        sensitive_fields=["phone"],
        store_payload=True,
        store=store,
    )
    token = "sk_live_abcdefghijklmnop"
    result = await action(Contact(email="a@b.c", phone=PHONE), token)
    events = await store.events(result.action_id)  # type: ignore[union-attr]

    serialised = [
        result.model_dump_json(),  # type: ignore[union-attr]
        repr(result),
        json.dumps([e.model_dump(mode="json") for e in events]),
    ]
    with closing(sqlite3.connect(db_path)) as connection:
        for table in ("oncer_actions", "oncer_events"):
            serialised.append(
                repr(connection.execute(f"SELECT * FROM {table}").fetchall())
            )
    for text in serialised:
        assert PHONE not in text
        assert token not in text


async def test_requires_approval_is_not_implemented_yet() -> None:
    with pytest.raises(NotImplementedError):
        oncer.action(type="x.y", keys=lambda: {"a": 1}, requires_approval=True)


@pytest.mark.parametrize(
    "options",
    [{"sensitive_fields": "phone"}, {"keys": None, "type": None}],
)
def test_invalid_options_are_rejected(options: dict[str, object]) -> None:
    # Any: deliberately invalid options, which wrap() must reject at runtime.
    full: dict[str, Any] = {"type": "x.y", "keys": lambda: {"a": 1}, **options}
    full = {k: v for k, v in full.items() if v is not None}
    with pytest.raises(TypeError):
        oncer.wrap(lambda: None, **full)


async def test_mode_comes_from_configure_then_env(
    store: SqliteStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    sentinel = object()

    async def f(a: int) -> object:
        return sentinel

    action = oncer.wrap(f, type="x.y", keys=lambda a: {"a": a}, store=store)
    monkeypatch.setenv("ONCER_MODE", " Shadow ")
    assert await action(1) is sentinel
    oncer.configure(mode="enforce")
    assert isinstance(await action(2), oncer.OncerResult)


def test_bad_env_mode_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ONCER_MODE", "dry-run")
    with pytest.raises(ValueError, match="ONCER_MODE"):
        config.current_mode()


@pytest.mark.parametrize(
    ("url", "path"),
    [
        ("sqlite:///oncer.db", Path("oncer.db")),
        ("sqlite:////tmp/x.db", Path("/tmp/x.db")),
        ("oncer.db", Path("oncer.db")),
        ("ledgers/oncer.db", Path("ledgers/oncer.db")),
        ("/tmp/x.db", Path("/tmp/x.db")),
        ("~/x.db", Path.home() / "x.db"),
        ("sqlite:///~/x.db", Path.home() / "x.db"),
        ("C:\\ledgers\\x.db", Path("C:\\ledgers\\x.db")),
    ],
)
def test_sqlite_urls_and_plain_paths(url: str, path: Path) -> None:
    assert config.parse_sqlite_url(url) == path


@pytest.mark.parametrize(
    "url",
    [
        "mysql://x",
        "sqlite:///",
        "sqlite://oncer.db",
        "file:oncer.db",
        "",
        "postgresql://h/db?prepared_statements=sometimes",
    ],
)
def test_bad_store_urls_are_rejected(url: str) -> None:
    with pytest.raises(ValueError):
        oncer.configure(store=url)


def test_rejected_store_urls_never_echo_the_password() -> None:
    with pytest.raises(ValueError) as raised:
        oncer.configure(store="mysql://jay:hunter2@db.example.com/app")
    assert "hunter2" not in str(raised.value)
    assert "jay:***@db.example.com" in str(raised.value)


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://jay@localhost/oncer",
        "postgres://jay:pw@db.example.com:6543/app?prepared_statements=false",
    ],
)
def test_postgres_urls_are_accepted_without_connecting(url: str) -> None:
    oncer.configure(store=url)


async def test_postgres_without_the_extra_says_what_to_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # None in sys.modules makes `import oncer.store.postgres` raise ImportError.
    monkeypatch.setitem(sys.modules, "oncer.store.postgres", None)
    oncer.configure(store="postgresql://jay@localhost/oncer")
    with pytest.raises(StoreError, match=r"pip install 'oncer\[postgres\]'"):
        await config.current_store()


async def test_configured_url_store_is_opened_once_per_loop(tmp_path: Path) -> None:
    oncer.configure(store=f"sqlite:///{tmp_path / 'a.db'}")
    first, second = await asyncio.gather(config.current_store(), config.current_store())
    assert first is second
    await config.close_current_store()
    assert (tmp_path / "a.db").exists()


async def test_env_store_url_is_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ONCER_STORE", f"sqlite:///{tmp_path / 'env.db'}")
    await config.current_store()
    await config.close_current_store()
    assert (tmp_path / "env.db").exists()


async def test_failed_open_is_not_cached(tmp_path: Path) -> None:
    oncer.configure(store=f"sqlite:///{tmp_path / 'missing' / 'x.db'}")
    with pytest.raises(sqlite3.OperationalError):
        await config.current_store()
    (tmp_path / "missing").mkdir()
    await config.current_store()
    await config.close_current_store()


async def test_configured_store_instance_is_used(store: SqliteStore) -> None:
    oncer.configure(store=store)
    assert await config.current_store() is store


def test_run_sync_and_sync_wrap(tmp_path: Path) -> None:
    oncer.configure(store=f"sqlite:///{tmp_path / 's.db'}")
    calls: list[str] = []

    def send(to: str) -> str:
        calls.append(to)
        return "sent"

    guarded = oncer.sync.wrap(send, type="email.send", keys=lambda to: {"to": to})
    first = guarded("a@b.c")
    second = guarded("a@b.c")

    assert calls == ["a@b.c"]
    assert isinstance(first, oncer.OncerResult) and first.value == "sent"
    assert (
        isinstance(second, oncer.OncerResult)
        and second.status is oncer.Status.COMMITTED
    )
    assert guarded.__name__ == "send"
    oncer.sync.close()


async def test_run_sync_inside_a_running_loop_raises_clearly() -> None:
    action = oncer.wrap(lambda a: a, type="x.y", keys=lambda a: {"a": a})
    with pytest.raises(RuntimeError, match="running event loop"):
        action.run_sync(1)


def test_sync_close_is_safe_when_nothing_was_opened() -> None:
    oncer.sync.close()
    oncer.sync.close()


def test_sync_close_twice_after_use(tmp_path: Path) -> None:
    oncer.configure(store=f"sqlite:///{tmp_path / 'c.db'}")
    oncer.sync.wrap(lambda a: a, type="x.y", keys=lambda a: {"a": a})(1)
    oncer.sync.close()
    oncer.sync.close()
    # Sync calls still work after close: the store is reopened on demand.
    again = oncer.sync.wrap(lambda a: a, type="x.y", keys=lambda a: {"a": a})(2)
    assert isinstance(again, oncer.OncerResult)
    oncer.sync.close()


def test_sync_close_never_raises_on_a_closed_or_stopped_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed = asyncio.new_event_loop()
    closed.close()
    monkeypatch.setattr(oncer.sync, "_loop", closed)
    oncer.sync.close()
    stopped = asyncio.new_event_loop()
    monkeypatch.setattr(oncer.sync, "_loop", stopped)
    oncer.sync.close()
    stopped.close()


def test_sync_close_swallows_store_errors_quietly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "e.db").touch()  # an existing ledger: no "created" line
    oncer.configure(store=f"sqlite:///{tmp_path / 'e.db'}")
    oncer.sync.wrap(lambda a: a, type="x.y", keys=lambda a: {"a": a})(1)

    async def failing_close() -> None:
        raise OSError("disk gone")

    monkeypatch.setattr(config, "close_current_store", failing_close)
    caplog.set_level(logging.WARNING, "oncer")
    oncer.sync.close()
    assert caplog.text == ""
    monkeypatch.undo()
    oncer.sync.close()


def test_async_process_with_a_configured_store_exits(tmp_path: Path) -> None:
    (tmp_path / "async.db").touch()  # an existing ledger: no "created" line
    script = (
        "import asyncio, oncer\n"
        f"oncer.configure(store='sqlite:///{tmp_path / 'async.db'}')\n"
        "async def f(a): return a\n"
        "action = oncer.wrap(f, type='x.y', keys=lambda a: {'a': a})\n"
        "print(asyncio.run(action(1)).status)\n"
    )
    done = subprocess.run(
        [sys.executable, "-W", "error", "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert (done.returncode, done.stdout, done.stderr) == (0, "COMMITTED\n", "")
    assert not (tmp_path / "async.db-wal").exists()


def test_process_using_sync_calls_exits_quietly(tmp_path: Path) -> None:
    (tmp_path / "exit.db").touch()  # an existing ledger: no "created" line
    script = (
        "import oncer\n"
        f"oncer.configure(store='sqlite:///{tmp_path / 'exit.db'}')\n"
        "f = oncer.sync.wrap(lambda a: a, type='x.y', keys=lambda a: {'a': a})\n"
        "print(f(1).status)\n"
    )
    done = subprocess.run(
        [sys.executable, "-W", "error", "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (done.returncode, done.stdout, done.stderr) == (0, "COMMITTED\n", "")
    # SQLite removes the WAL file when the last connection closes cleanly.
    assert not (tmp_path / "exit.db-wal").exists()


def test_declared_actions_are_found_by_type_while_they_exist() -> None:
    import gc

    from oncer.action import declared_actions

    def save(a: int) -> int:
        return a

    first = oncer.wrap(save, type="test.registry.one", keys=lambda a: {"a": a})
    assert declared_actions("test.registry.one") == [first]
    second = oncer.wrap(save, type="test.registry.one", keys=lambda a: {"a": a})
    assert declared_actions("test.registry.one") == [first, second]
    del first, second
    gc.collect()
    assert declared_actions("test.registry.one") == []
    assert declared_actions("test.registry.never") == []


async def test_a_plain_path_store_opens_a_sqlite_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    oncer.configure(store="ledgers.db")
    try:
        store = await config.current_store()
        assert isinstance(store, SqliteStore)
        assert (tmp_path / "ledgers.db").is_file()
    finally:
        await config.close_current_store()
        oncer.configure()


async def test_a_plain_path_in_oncer_store_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ONCER_STORE", str(tmp_path / "env.db"))
    oncer.configure()
    try:
        assert isinstance(await config.current_store(), SqliteStore)
        assert (tmp_path / "env.db").is_file()
    finally:
        await config.close_current_store()
