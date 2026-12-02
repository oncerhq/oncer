"""SQLite ledger store (the default)."""

import asyncio
import builtins
import json
import sqlite3
import time
from collections.abc import AsyncIterator, Set
from contextlib import asynccontextmanager
from pathlib import Path
from types import TracebackType
from typing import Self

import aiosqlite
from pydantic import JsonValue

from oncer.core.errors import ActionNotFoundError, StatusConflictError
from oncer.core.ids import canonical_json
from oncer.core.models import (
    ActionEvent,
    ActionPatch,
    ActionRow,
    EventType,
    ListFilter,
    NewAction,
    NewEvent,
    NewShadowIssue,
    ShadowIssue,
    ShadowIssueFilter,
    parse_event_type,
)
from oncer.core.redact import RedactedJson, redact
from oncer.core.status import Status, ensure_edge_allowed
from oncer.core.timestamps import format_timestamp, now_timestamp, parse_timestamp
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
        # One connection serves all coroutines; transactions on it must not interleave.
        self._lock = asyncio.Lock()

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
            connection.row_factory = aiosqlite.Row
        except BaseException:
            await connection.close()
            raise
        return cls(connection)

    async def schema_version(self) -> int:
        """Return the highest applied migration version."""
        return await current_schema_version(self._connection)

    async def get_or_create(self, new: NewAction) -> ActionRow:
        """Insert a PENDING row (plus `intent_recorded`) unless it exists; return it."""
        async with self._write_transaction():
            now = now_timestamp()
            cursor = await self._connection.execute(
                "INSERT INTO oncer_actions (action_id, action_type, connector,"
                " business_keys, payload_hash, payload, mode, status, attempts,"
                " created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)"
                " ON CONFLICT (action_id) DO NOTHING",
                (
                    new.action_id,
                    new.action_type,
                    new.connector,
                    _to_json(new.business_keys),
                    new.payload_hash,
                    _to_json(new.payload),
                    new.mode.value,
                    Status.PENDING.value,
                    now,
                    now,
                ),
            )
            if cursor.rowcount == 1:
                intent = redact(
                    {"action_type": new.action_type, "mode": new.mode.value}, ()
                )
                await self._insert_event(
                    new.action_id, EventType.INTENT_RECORDED, intent, now
                )
            return await self._fetch_action(new.action_id)

    async def get(self, action_id: str) -> ActionRow:
        """Return one action, or raise ActionNotFoundError."""
        async with self._lock:
            return await self._fetch_action(action_id)

    async def replace_payload(
        self, action_id: str, payload_hash: str, payload: RedactedJson | None
    ) -> ActionRow:
        """Give a FAILED action a new payload and log `payload_replaced`."""
        async with self._write_transaction():
            current = await self._fetch_action(action_id)
            # Only FAILED: nothing happened externally, so the old intent is moot.
            if current.status is not Status.FAILED:
                raise StatusConflictError(
                    f"{action_id} is {current.status}; only FAILED actions"
                    " may get a new payload"
                )
            now = now_timestamp()
            await self._connection.execute(
                "UPDATE oncer_actions SET payload_hash = ?, payload = ?,"
                " updated_at = ? WHERE action_id = ?",
                (payload_hash, _to_json(payload), now, action_id),
            )
            hashes = redact(
                {
                    "old_payload_hash": current.payload_hash,
                    "new_payload_hash": payload_hash,
                },
                (),
            )
            await self._insert_event(action_id, EventType.PAYLOAD_REPLACED, hashes, now)
            return await self._fetch_action(action_id)

    async def transition(
        self, action_id: str, from_: Set[Status], to: Status, patch: ActionPatch
    ) -> ActionRow:
        """Atomically move an action to `to` and log `status_changed`."""
        async with self._write_transaction():
            current = (await self._fetch_action(action_id)).status
            if current not in from_:
                expected = ", ".join(sorted(from_))
                raise StatusConflictError(
                    f"{action_id} is {current}, expected one of: {expected}"
                )
            ensure_edge_allowed(current, to)
            now = now_timestamp()
            assignments, values = _patch_assignments(patch)
            await self._connection.execute(
                "UPDATE oncer_actions SET status = ?, updated_at = ?,"
                f" attempts = attempts + ?{assignments} WHERE action_id = ?",
                (to.value, now, int(patch.increment_attempts), *values, action_id),
            )
            change = redact({"from": current.value, "to": to.value}, ())
            await self._insert_event(action_id, EventType.STATUS_CHANGED, change, now)
            return await self._fetch_action(action_id)

    async def append_event(self, event: NewEvent) -> None:
        """Append one event to an existing action's log."""
        async with self._write_transaction():
            await self._fetch_action(event.action_id)
            await self._insert_event(
                event.action_id, event.type, event.data, now_timestamp()
            )

    async def list(self, filter: ListFilter) -> builtins.list[ActionRow]:
        """Return actions matching `filter`, newest first."""
        conditions: builtins.list[str] = []
        values: builtins.list[str | int] = []
        if filter.status is not None:
            conditions.append("status = ?")
            values.append(filter.status.value)
        if filter.connector is not None:
            conditions.append("connector = ?")
            values.append(filter.connector)
        if filter.action_type is not None:
            conditions.append("action_type = ?")
            values.append(filter.action_type)
        if filter.since is not None:
            conditions.append("created_at >= ?")
            values.append(format_timestamp(filter.since))
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        async with self._lock:
            cursor = await self._connection.execute(
                f"SELECT * FROM oncer_actions{where}"
                " ORDER BY created_at DESC, action_id LIMIT ?",
                (*values, filter.limit),
            )
            rows = await cursor.fetchall()
        return [_action_from_row(row) for row in rows]

    async def record_shadow_issue(self, issue: NewShadowIssue) -> None:
        """Record a shadow-mode problem that has no action ID."""
        async with self._write_transaction():
            await self._connection.execute(
                "INSERT INTO oncer_shadow_issues"
                " (at, action_type, connector, issue, error_type)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    now_timestamp(),
                    issue.action_type,
                    issue.connector,
                    issue.issue.value,
                    issue.error_type,
                ),
            )

    async def shadow_issues(
        self, filter: ShadowIssueFilter
    ) -> builtins.list[ShadowIssue]:
        """Return recorded shadow-mode problems, newest first."""
        where = ""
        values: builtins.list[str | int] = []
        if filter.since is not None:
            where = " WHERE at >= ?"
            values.append(format_timestamp(filter.since))
        async with self._lock:
            cursor = await self._connection.execute(
                f"SELECT * FROM oncer_shadow_issues{where} ORDER BY id DESC LIMIT ?",
                (*values, filter.limit),
            )
            rows = await cursor.fetchall()
        return [
            ShadowIssue(
                id=row["id"],
                at=parse_timestamp(row["at"]),
                action_type=row["action_type"],
                connector=row["connector"],
                issue=row["issue"],
                error_type=row["error_type"],
            )
            for row in rows
        ]

    async def events(self, action_id: str) -> builtins.list[ActionEvent]:
        """Return an action's events in the order they were written."""
        async with self._lock:
            cursor = await self._connection.execute(
                "SELECT * FROM oncer_events WHERE action_id = ? ORDER BY id",
                (action_id,),
            )
            rows = await cursor.fetchall()
        return [_event_from_row(row) for row in rows]

    @asynccontextmanager
    async def _write_transaction(self) -> AsyncIterator[None]:
        async with self._lock:
            await self._connection.execute("BEGIN IMMEDIATE")
            try:
                yield
                await self._connection.execute("COMMIT")
            except BaseException:
                # SQLite may already have rolled back; a second ROLLBACK would mask
                # the original error.
                if self._connection.in_transaction:
                    await self._connection.execute("ROLLBACK")
                raise

    async def _fetch_action(self, action_id: str) -> ActionRow:
        cursor = await self._connection.execute(
            "SELECT * FROM oncer_actions WHERE action_id = ?", (action_id,)
        )
        row = await cursor.fetchone()
        if row is None:
            raise ActionNotFoundError(f"no ledger row for {action_id}")
        return _action_from_row(row)

    async def _insert_event(
        self,
        action_id: str,
        event_type: EventType,
        data: RedactedJson | None,
        at: str,
    ) -> None:
        await self._connection.execute(
            "INSERT INTO oncer_events (action_id, at, type, data) VALUES (?, ?, ?, ?)",
            (action_id, at, event_type.value, _to_json(data)),
        )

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


def _to_json(data: RedactedJson | None) -> str | None:
    return None if data is None else canonical_json(data.value)


def _from_json(text: str | None) -> JsonValue:
    if text is None:
        return None
    parsed: JsonValue = json.loads(text)
    return parsed


def _patch_assignments(patch: ActionPatch) -> tuple[str, builtins.list[str]]:
    changes: dict[str, str] = {}
    if patch.external_ref is not None:
        changes["external_ref"] = patch.external_ref
    if patch.evidence is not None:
        changes["evidence"] = canonical_json(patch.evidence.value)
    if patch.shadow_findings is not None:
        changes["shadow_findings"] = canonical_json(patch.shadow_findings.value)
    if patch.last_error is not None:
        changes["last_error"] = patch.last_error.value
    if patch.resolved_by is not None:
        changes["resolved_by"] = patch.resolved_by
    # Column names come from the fixed list above, never from input.
    assignments = "".join(f", {column} = ?" for column in changes)
    return assignments, builtins.list(changes.values())


def _action_from_row(row: sqlite3.Row) -> ActionRow:
    return ActionRow(
        action_id=row["action_id"],
        action_type=row["action_type"],
        connector=row["connector"],
        business_keys=_from_json(row["business_keys"]),
        payload_hash=row["payload_hash"],
        payload=_from_json(row["payload"]),
        mode=row["mode"],
        status=row["status"],
        attempts=row["attempts"],
        external_ref=row["external_ref"],
        evidence=_from_json(row["evidence"]),
        shadow_findings=_from_json(row["shadow_findings"]),
        last_error=row["last_error"],
        created_at=parse_timestamp(row["created_at"]),
        updated_at=parse_timestamp(row["updated_at"]),
        resolved_by=row["resolved_by"],
    )


def _event_from_row(row: sqlite3.Row) -> ActionEvent:
    return ActionEvent(
        id=row["id"],
        action_id=row["action_id"],
        at=parse_timestamp(row["at"]),
        type=parse_event_type(row["type"]),
        data=_from_json(row["data"]),
    )
