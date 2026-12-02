import sqlite3
from contextlib import closing
from pathlib import Path

import aiosqlite
import pytest

from oncer.store import SqliteStore, StoreError
from oncer.store import sqlite as sqlite_store
from oncer.store.migrate import current_schema_version


async def test_refuses_sqlite_without_strict_tables(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 36, 0))
    with pytest.raises(StoreError, match=r"needs SQLite 3\.37\.0\+"):
        await SqliteStore.open(db_path)


async def test_refuses_to_open_when_wal_is_not_enabled(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def journal_mode_refused(connection: aiosqlite.Connection) -> str:
        return "delete"

    monkeypatch.setattr(sqlite_store, "_enable_wal", journal_mode_refused)
    with pytest.raises(StoreError, match="WAL"):
        await SqliteStore.open(db_path)
    # The failed open must not have created any ledger tables.
    with closing(sqlite3.connect(db_path)) as connection:
        assert connection.execute("SELECT name FROM sqlite_master").fetchall() == []


async def test_gives_up_when_the_database_stays_locked(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sqlite_store, "_BUSY_TIMEOUT_SECONDS", 0.05)
    with closing(sqlite3.connect(db_path, isolation_level=None)) as holder:
        holder.execute("BEGIN EXCLUSIVE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            await SqliteStore.open(db_path)
        holder.execute("ROLLBACK")


async def test_schema_version_of_an_empty_database_is_0(db_path: Path) -> None:
    async with aiosqlite.connect(db_path) as connection:
        assert await current_schema_version(connection) == 0
