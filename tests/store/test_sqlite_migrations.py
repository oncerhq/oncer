import asyncio
import sqlite3
from collections.abc import AsyncIterator
from contextlib import closing
from pathlib import Path

import aiosqlite
import pytest

from oncer.core.timestamps import TIMESTAMP_LENGTH
from oncer.store import MigrationError, SqliteStore
from oncer.store.migrate import Migration, apply_migrations, load_sqlite_migrations

LATEST = len(load_sqlite_migrations())
BROKEN_NEXT_MIGRATION = Migration(
    version=LATEST + 1,
    name="broken",
    sql="CREATE TABLE created_before_failure (x INTEGER);\nCREATE TABLE broken (;\n",
)


def table_names(db_path: Path) -> set[str]:
    with closing(sqlite3.connect(db_path)) as connection:
        rows = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        return {row[0] for row in rows}


def migration_rows(db_path: Path) -> list[tuple[int, str, str]]:
    with closing(sqlite3.connect(db_path)) as connection:
        return connection.execute(
            "SELECT version, name, applied_at FROM oncer_schema_migrations"
            " ORDER BY version"
        ).fetchall()


@pytest.fixture
async def raw_connection(db_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    connection = await aiosqlite.connect(db_path, isolation_level=None)
    yield connection
    await connection.close()


async def test_fresh_database_is_migrated_to_the_latest_version(
    db_path: Path,
) -> None:
    async with await SqliteStore.open(db_path) as store:
        assert await store.schema_version() == LATEST == 3
    rows = migration_rows(db_path)
    assert [row[:2] for row in rows] == [
        (1, "initial"),
        (2, "shadow_issues"),
        (3, "events_at_index"),
    ]
    assert all(len(applied_at) == TIMESTAMP_LENGTH for *_, applied_at in rows)


async def test_version_1_database_upgrades_and_keeps_its_data(
    db_path: Path, raw_connection: aiosqlite.Connection
) -> None:
    await apply_migrations(raw_connection, load_sqlite_migrations()[:1])
    await raw_connection.execute(
        "INSERT INTO oncer_leases (key, owner, expires_at) VALUES ('k', 'w', 'x')"
    )

    async with await SqliteStore.open(db_path) as store:
        assert await store.schema_version() == LATEST

    assert "oncer_shadow_issues" in table_names(db_path)
    with closing(sqlite3.connect(db_path)) as connection:
        assert connection.execute("SELECT key FROM oncer_leases").fetchall() == [("k",)]


async def test_reopening_applies_nothing_and_keeps_data(db_path: Path) -> None:
    async with await SqliteStore.open(db_path):
        pass
    rows_after_first_open = migration_rows(db_path)
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute(
            "INSERT INTO oncer_leases (key, owner, expires_at) VALUES ('k', 'w', 'x')"
        )

    async with await SqliteStore.open(db_path) as store:
        assert await store.schema_version() == LATEST

    assert migration_rows(db_path) == rows_after_first_open
    with closing(sqlite3.connect(db_path)) as connection:
        assert connection.execute("SELECT key FROM oncer_leases").fetchall() == [("k",)]


# Repeated on fresh files because the lock races it guards against are timing-dependent.
@pytest.mark.parametrize("attempt", range(20))
async def test_concurrent_openers_all_end_at_the_latest_version(
    db_path: Path, attempt: int
) -> None:
    results = await asyncio.gather(
        *(SqliteStore.open(db_path) for _ in range(10)), return_exceptions=True
    )
    stores = [result for result in results if isinstance(result, SqliteStore)]
    try:
        errors = [result for result in results if isinstance(result, BaseException)]
        assert errors == []
        versions = [await store.schema_version() for store in stores]
    finally:
        await asyncio.gather(*(store.close() for store in stores))
    assert versions == [LATEST] * 10
    assert [row[0] for row in migration_rows(db_path)] == list(range(1, LATEST + 1))


async def test_failed_migration_rolls_back_completely(
    db_path: Path, raw_connection: aiosqlite.Connection
) -> None:
    initial = load_sqlite_migrations()
    assert await apply_migrations(raw_connection, initial) == LATEST

    with pytest.raises(sqlite3.OperationalError):
        await apply_migrations(raw_connection, [*initial, BROKEN_NEXT_MIGRATION])

    assert not raw_connection.in_transaction
    assert "created_before_failure" not in table_names(db_path)
    assert [row[0] for row in migration_rows(db_path)] == list(range(1, LATEST + 1))


async def test_failed_first_migration_leaves_an_empty_database(
    db_path: Path, raw_connection: aiosqlite.Connection
) -> None:
    broken_first = Migration(1, "broken", BROKEN_NEXT_MIGRATION.sql)
    with pytest.raises(sqlite3.OperationalError):
        await apply_migrations(raw_connection, [broken_first])
    assert table_names(db_path) == set()


async def test_refuses_a_database_newer_than_the_code(
    db_path: Path, raw_connection: aiosqlite.Connection
) -> None:
    await apply_migrations(raw_connection, load_sqlite_migrations())
    with pytest.raises(MigrationError, match="upgrade Oncer"):
        await apply_migrations(raw_connection, [])
    assert not raw_connection.in_transaction


async def test_open_enables_wal_and_foreign_keys(store: SqliteStore) -> None:
    cursor = await store._connection.execute("PRAGMA journal_mode")
    assert tuple(await cursor.fetchone() or ()) == ("wal",)
    cursor = await store._connection.execute("PRAGMA foreign_keys")
    assert tuple(await cursor.fetchone() or ()) == (1,)
