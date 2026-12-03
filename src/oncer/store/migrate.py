"""Versioned schema migrations: shared loading and checks, plus the SQLite runner."""

import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from importlib.resources import files
from importlib.resources.abc import Traversable

import aiosqlite

from oncer.core.timestamps import now_timestamp
from oncer.store.errors import MigrationError

_MIGRATION_FILE_NAME = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")

_CREATE_MIGRATIONS_TABLE = """
CREATE TABLE IF NOT EXISTS oncer_schema_migrations (
    version    INTEGER PRIMARY KEY NOT NULL,
    name       TEXT NOT NULL,
    applied_at TEXT NOT NULL
) STRICT
"""


@dataclass(frozen=True)
class Migration:
    """One versioned schema change."""

    version: int
    name: str
    sql: str


def sqlite_migrations_directory() -> Traversable:
    """Return the packaged directory holding the SQLite migration files."""
    return files("oncer.store") / "migrations" / "sqlite"


def load_migrations(directory: Traversable) -> list[Migration]:
    """Load `NNNN_name.sql` files from a directory, ordered and checked for gaps."""
    migrations: list[Migration] = []
    for entry in directory.iterdir():
        if not entry.is_file() or not entry.name.endswith(".sql"):
            continue
        match = _MIGRATION_FILE_NAME.match(entry.name)
        if match is None:
            raise MigrationError(
                f"migration file name must look like 0001_name.sql: {entry.name}"
            )
        migrations.append(
            Migration(int(match[1]), match[2], entry.read_text(encoding="utf-8"))
        )
    migrations.sort(key=lambda migration: migration.version)
    expected_versions = list(range(1, len(migrations) + 1))
    actual_versions = [migration.version for migration in migrations]
    if actual_versions != expected_versions:
        raise MigrationError(
            f"migration versions must be 1..n with no gaps: {actual_versions}"
        )
    return migrations


def load_sqlite_migrations() -> list[Migration]:
    """Load the SQLite migrations bundled with the package."""
    return load_migrations(sqlite_migrations_directory())


def postgres_migrations_directory() -> Traversable:
    """Return the packaged directory holding the Postgres migration files."""
    return files("oncer.store") / "migrations" / "postgres"


def load_postgres_migrations() -> list[Migration]:
    """Load the Postgres migrations bundled with the package."""
    return load_migrations(postgres_migrations_directory())


def split_sql_statements(sql: str) -> list[str]:
    """Split a migration script into single statements, keeping trigger bodies whole."""
    statements: list[str] = []
    pending = ""
    for line in sql.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            statements.append(pending.strip())
            pending = ""
    if any(_is_sql(line) for line in pending.splitlines()):
        raise MigrationError("migration ends with an incomplete statement")
    return statements


def _is_sql(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("--")


async def apply_migrations(
    connection: aiosqlite.Connection, migrations: Sequence[Migration]
) -> int:
    """Apply pending migrations in one transaction; return the resulting version.

    The connection must be in autocommit mode (`isolation_level=None`).
    """
    # IMMEDIATE takes the write lock before reading the applied versions, so concurrent
    # openers queue behind each other instead of applying the same migration twice.
    await connection.execute("BEGIN IMMEDIATE")
    try:
        await connection.execute(_CREATE_MIGRATIONS_TABLE)
        applied = await _applied_versions(connection)
        reject_unknown_versions(applied, migrations)
        for migration in migrations:
            if migration.version not in applied:
                await _apply_one(connection, migration)
                applied.add(migration.version)
        await connection.execute("COMMIT")
    except BaseException:
        # SQLite rolls back by itself on some errors; a second ROLLBACK would then
        # fail and hide the original error.
        if connection.in_transaction:
            await connection.execute("ROLLBACK")
        raise
    return max(applied, default=0)


async def current_schema_version(connection: aiosqlite.Connection) -> int:
    """Return the highest applied migration version, or 0 for an empty database."""
    cursor = await connection.execute(
        "SELECT name FROM sqlite_master"
        " WHERE type = 'table' AND name = 'oncer_schema_migrations'"
    )
    if await cursor.fetchone() is None:
        return 0
    return max(await _applied_versions(connection), default=0)


async def _applied_versions(connection: aiosqlite.Connection) -> set[int]:
    cursor = await connection.execute("SELECT version FROM oncer_schema_migrations")
    return {int(row[0]) for row in await cursor.fetchall()}


def reject_unknown_versions(applied: set[int], migrations: Sequence[Migration]) -> None:
    """Raise MigrationError if the database has versions this Oncer doesn't know."""
    unknown = applied - {migration.version for migration in migrations}
    if unknown:
        raise MigrationError(
            f"database has schema versions {sorted(unknown)} that this version "
            "of Oncer does not know; upgrade Oncer before opening it"
        )


async def _apply_one(connection: aiosqlite.Connection, migration: Migration) -> None:
    # Not executescript(): it commits any open transaction first, breaking atomicity.
    for statement in split_sql_statements(migration.sql):
        await connection.execute(statement)
    await connection.execute(
        "INSERT INTO oncer_schema_migrations (version, name, applied_at)"
        " VALUES (?, ?, ?)",
        (migration.version, migration.name, now_timestamp()),
    )
