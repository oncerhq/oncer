"""Global settings: which store, which mode, what the agent is told."""

import asyncio
import logging
import os
import re
import weakref
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from oncer.core.models import Mode
from oncer.core.recovery import recover_store
from oncer.core.results import AgentMessages
from oncer.store.base import LedgerStore
from oncer.store.errors import StoreError
from oncer.store.sqlite import SqliteStore
from oncer.store.urls import is_postgres_url, mask_url, split_postgres_url

DEFAULT_STORE_URL = "sqlite:///oncer.db"
_SQLITE_PREFIX = "sqlite:///"
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]+:")

logger = logging.getLogger("oncer")


@dataclass
class _Settings:
    store: str | LedgerStore | None = None
    mode: Mode | None = None
    messages: AgentMessages = field(default_factory=AgentMessages)


class _ClosableStore(LedgerStore, Protocol):
    async def close(self) -> None: ...


_settings = _Settings()
# Stores are bound to the event loop that opened them, so each loop gets its own.
_opening: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, "asyncio.Task[LedgerStore]"
] = weakref.WeakKeyDictionary()
# One per loop: closes that loop's store when the loop shuts down.
_closers: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, AsyncGenerator[None, None]
] = weakref.WeakKeyDictionary()


def configure(
    *,
    store: str | LedgerStore | None = None,
    mode: Mode | str | None = None,
    agent_messages: AgentMessages | None = None,
) -> None:
    """Set the global store, mode and agent messages. Call it before the first action.

    `store` is a file path (`oncer.db`, `~/ledgers/oncer.db`), a URL
    (`sqlite:////absolute.db`, `postgresql://user:password@host/db`) or a store
    instance. Unset values fall
    back to ONCER_STORE / ONCER_MODE, then defaults.
    """
    if isinstance(store, str):
        check_store_url(store)
    _settings.store = store
    _settings.mode = None if mode is None else Mode(mode)
    _settings.messages = agent_messages or AgentMessages()
    _opening.clear()


def current_mode() -> Mode:
    """The configured mode, else ONCER_MODE, else enforce."""
    if _settings.mode is not None:
        return _settings.mode
    from_env = os.environ.get("ONCER_MODE")
    if from_env:
        try:
            return Mode(from_env.strip().lower())
        except ValueError:
            raise ValueError(
                f"ONCER_MODE must be 'enforce' or 'shadow', got {from_env!r}"
            ) from None
    return Mode.ENFORCE


def current_messages() -> AgentMessages:
    """The configured agent messages."""
    return _settings.messages


async def current_store() -> LedgerStore:
    """The configured store for the running event loop, opened on first use."""
    if _settings.store is not None and not isinstance(_settings.store, str):
        return _settings.store
    loop = asyncio.get_running_loop()
    task = _opening.get(loop)
    if task is None:
        task = loop.create_task(_open(_store_url()))
        _opening[loop] = task
    try:
        return await asyncio.shield(task)
    except Exception:
        # Don't cache a failed open; the next call tries again.
        if _opening.get(loop) is task:
            del _opening[loop]
        raise


async def close_current_store() -> None:
    """Close the store opened for the running event loop, if any."""
    loop = asyncio.get_running_loop()
    _opening.pop(loop, None)
    closer = _closers.pop(loop, None)
    if closer is not None:
        await closer.aclose()


def check_store_url(url: str) -> None:
    """Raise ValueError unless `url` is a SQLite or Postgres store URL."""
    if is_postgres_url(url):
        split_postgres_url(url)
    else:
        parse_sqlite_url(url)


def parse_sqlite_url(url: str) -> Path:
    """The SQLite file a store setting names, or ValueError.

    `sqlite:///relative.db`, `sqlite:////absolute.db`, or a plain file path
    (relative, absolute, or starting with ~).
    """
    if url.startswith(_SQLITE_PREFIX):
        path = url[len(_SQLITE_PREFIX) :]
    elif _has_scheme(url) or not url.strip():
        raise ValueError(
            f"unsupported store URL {mask_url(url)!r}; use a file path (oncer.db),"
            " sqlite:///relative.db, sqlite:////absolute/path.db or"
            " postgresql://user@host/database"
        )
    else:
        path = url
    if not path:
        raise ValueError("the SQLite store URL has no file path: sqlite:///oncer.db")
    return Path(path).expanduser()


def _has_scheme(url: str) -> bool:
    # One letter before the colon is a Windows drive (C:\ledger.db), not a scheme.
    return "://" in url or _SCHEME.match(url) is not None


def _store_url() -> str:
    if isinstance(_settings.store, str):
        return _settings.store
    return os.environ.get("ONCER_STORE") or DEFAULT_STORE_URL


async def _open(url: str) -> LedgerStore:
    store: _ClosableStore
    if is_postgres_url(url):
        store = await open_postgres_store(url)
    else:
        path = parse_sqlite_url(url)
        is_new = not await asyncio.to_thread(path.exists)
        store = await SqliteStore.open(path)
        if is_new:
            # Only way a first-time user learns where the ledger went.
            hint = (
                " (set ONCER_STORE to choose where; in production use one fixed"
                " path or a Postgres URL)"
                if url == DEFAULT_STORE_URL
                else ""
            )
            logger.warning("oncer: created a new ledger at %s%s", path.resolve(), hint)
    # The "on startup" recovery sweep: once per process per opened store.
    try:
        await recover_store(store)
    except BaseException:
        await store.close()
        raise
    closer = _close_with_loop(store)
    await anext(closer)
    _closers[asyncio.get_running_loop()] = closer
    return store


async def open_postgres_store(url: str) -> _ClosableStore:
    """Open a Postgres store, or explain which extra to install."""
    try:
        from oncer.store.postgres import PostgresStore
    except ImportError:
        raise StoreError(
            "Postgres support needs the postgres extra: pip install 'oncer[postgres]'"
        ) from None
    return await PostgresStore.open(url)


async def _close_with_loop(store: _ClosableStore) -> AsyncGenerator[None, None]:
    """Close `store` when its event loop shuts down.

    asyncio.run (and asyncio.Runner) finalise unfinished async generators before
    closing the loop. Without this, aiosqlite's worker thread (or Postgres's pool)
    would keep the process alive after the program's last line.
    """
    try:
        yield
    finally:
        await store.close()
