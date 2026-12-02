"""SQLite ledger store (the default)."""

import asyncio
import sqlite3
import time
from pathlib import Path
from types import TracebackType
from typing import Self

import aiosqlite

from oncer.store.errors import StoreError
from oncer.store.migrate import (
    apply_migrations,
    current_schema_version,
    load_sqlite_migrations,
)

# STRICT tables need SQLite 3.37.
MINIMUM_SQLITE_VERSION = (3, 37, 0)

# How long a writer waits for the lock before failing with "database is locked".
_BUSY_TIMEOUT_SECONDS = 5.0
_WAL_RETRY_INTERVAL_SECONDS = 0.01


class SqliteStore:
    """Ledger store backed by a single SQLite file."""

    def __init__(self, connection: aiosqlite.Connection) -> None:
        self._connection = connection

    @classmethod
    async def open(cls, path: str | Path) -> Self:
        """Open or create the database at `path` and apply pending migrations."""
        _require_supported_sqlite()
        connection = await aiosqlite.connect(
            path, isolation_level=None, timeout=_BUSY_TIMEOUT_SECONDS
        )
        try:
            await _configure(connection)
            await apply_migrations(connection, load_sqlite_migrations())
        except BaseException:
            await connection.close()
            raise
        return cls(connection)

    async def schema_version(self) -> int:
        """Return the highest applied migration version."""
        return await current_schema_version(self._connection)

    async def close(self) -> None:
        """Close the underlying connection."""
        await self._connection.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()


def _require_supported_sqlite() -> None:
    if sqlite3.sqlite_version_info < MINIMUM_SQLITE_VERSION:
        minimum = ".".join(str(part) for part in MINIMUM_SQLITE_VERSION)
        raise StoreError(
            f"Oncer needs SQLite {minimum}+, found {sqlite3.sqlite_version}"
        )


async def _configure(connection: aiosqlite.Connection) -> None:
    await connection.execute("PRAGMA foreign_keys = ON")
    journal_mode = await _enable_wal(connection)
    # In-memory databases report "memory"; anything else means WAL was refused
    # (e.g. on a network filesystem) and concurrent workers would not be safe.
    if journal_mode not in ("wal", "memory"):
        raise StoreError(f"could not enable WAL journal mode (got {journal_mode!r})")


async def _enable_wal(connection: aiosqlite.Connection) -> str | None:
    # Switching a fresh file to WAL needs an exclusive lock, and SQLite can report
    # SQLITE_BUSY without honouring the busy timeout, so retry until that expires.
    deadline = time.monotonic() + _BUSY_TIMEOUT_SECONDS
    while True:
        try:
            cursor = await connection.execute("PRAGMA journal_mode = WAL")
            row = await cursor.fetchone()
            return None if row is None else str(row[0]).lower()
        except sqlite3.OperationalError as error:
            if not _is_busy(error) or time.monotonic() >= deadline:
                raise
        await asyncio.sleep(_WAL_RETRY_INTERVAL_SECONDS)


def _is_busy(error: sqlite3.OperationalError) -> bool:
    # The low byte is the primary result code, shared by extended BUSY_* codes.
    return error.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY
