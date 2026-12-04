"""Postgres ledger store (`oncer[postgres]`), for workers on many machines.

Lock order, to rule out deadlocks: a transaction locks one action row first, then
lease rows in key order. Recovery, which locks many action rows, skips any that are
already locked instead of waiting. Action rows are locked FOR NO KEY UPDATE, so event
inserts (whose foreign-key check takes KEY SHARE) never wait on them.
"""

import asyncio
import builtins
import functools
import logging
import random
from collections.abc import AsyncIterator, Callable, Coroutine, Sequence, Set
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Any, Concatenate, ParamSpec, Self, TypeVar

import psycopg
from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from oncer.core.errors import ActionNotFoundError, LeaseLostError, StatusConflictError
from oncer.core.models import (
    ActionEvent,
    ActionPatch,
    ActionRow,
    EventFilter,
    EventType,
    LeaseOutcome,
    ListFilter,
    NewAction,
    NewEvent,
    NewShadowIssue,
    ShadowIssue,
    ShadowIssueFilter,
    parse_event_type,
)
from oncer.core.redact import RedactedJson, redact
from oncer.core.status import Status, Trigger, ensure_edge_allowed, next_status
from oncer.core.timestamps import format_timestamp
from oncer.store.errors import StoreError
from oncer.store.migrate import (
    Migration,
    load_postgres_migrations,
    reject_unknown_versions,
)
from oncer.store.urls import mask_text, mask_url, split_postgres_url

Connection = AsyncConnection[DictRow]

POOL_MIN_SIZE = 1
POOL_MAX_SIZE = 10
# Any fixed number works; it only has to be the same for every Oncer process.
_MIGRATION_LOCK_ID = 0x6F6E636572

# SQLSTATE 40P01 and 40001: Postgres aborted the transaction, so it can run again.
_RETRYABLE = (psycopg.errors.DeadlockDetected, psycopg.errors.SerializationFailure)
_RETRY_JITTER_SECONDS = (0.01, 0.05)

logger = logging.getLogger("oncer")
P = ParamSpec("P")
T = TypeVar("T")

_CREATE_MIGRATIONS_TABLE = """
CREATE TABLE IF NOT EXISTS oncer_schema_migrations (
    version    integer PRIMARY KEY,
    name       text NOT NULL,
    applied_at timestamptz NOT NULL
)
"""


class _Busy(Exception):
    """Rolls back a lease attempt that found one of its keys held by another owner."""

    def __init__(self, outcome: LeaseOutcome) -> None:
        super().__init__(outcome)
        self.outcome = outcome


# Any: `async def` methods are typed Coroutine[Any, Any, T], and wrapping must match.
StoreMethod = Callable[Concatenate["PostgresStore", P], Coroutine[Any, Any, T]]


def _retry_once_on_conflict(method: StoreMethod[P, T]) -> StoreMethod[P, T]:
    """Run a write transaction again, once, if Postgres aborted it for a conflict.

    Safe because an aborted transaction changed nothing. Lock ordering should make
    deadlocks impossible; this keeps a future ordering mistake from failing a call.
    """

    @functools.wraps(method)
    async def run(store: "PostgresStore", /, *args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return await method(store, *args, **kwargs)
        except _RETRYABLE as error:
            logger.warning(
                "oncer: retrying a Postgres transaction after %s",
                type(error).__name__,
            )
            await asyncio.sleep(random.uniform(*_RETRY_JITTER_SECONDS))
            return await method(store, *args, **kwargs)

    return run


class PostgresStore:
    """Ledger store backed by Postgres; lease expiry follows the database's clock."""

    def __init__(self, pool: AsyncConnectionPool[Connection]) -> None:
        self._pool = pool

    @classmethod
    async def open(cls, url: str, *, prepared_statements: bool | None = None) -> Self:
        """Connect to the database at `url` and apply pending migrations.

        Set `prepared_statements=False` (or add `?prepared_statements=false` to the
        URL) behind a pooler in transaction mode, such as PgBouncer, Supabase's or
        Neon's, which can't keep prepared statements between transactions.
        """
        conninfo, from_url = split_postgres_url(url)
        prepare = from_url if prepared_statements is None else prepared_statements
        options: dict[str, object] = {"autocommit": True, "row_factory": dict_row}
        if not prepare:
            options["prepare_threshold"] = None
        try:
            # Never prepares: each migration query runs once.
            async with await AsyncConnection.connect(
                conninfo, autocommit=True, row_factory=dict_row, prepare_threshold=None
            ) as connection:
                await apply_migrations(connection, load_postgres_migrations())
        except psycopg.OperationalError as error:
            # psycopg's message names host and user but never the password; mask
            # anyway, and drop the chain so nothing else can echo the URL.
            raise StoreError(
                f"could not connect to {mask_url(url)}: {mask_text(str(error), url)}"
            ) from None
        pool = AsyncConnectionPool(
            conninfo,
            connection_class=Connection,
            kwargs=options,
            min_size=POOL_MIN_SIZE,
            max_size=POOL_MAX_SIZE,
            open=False,
        )
        await pool.open()
        return cls(pool)

    async def schema_version(self) -> int:
        """Return the highest applied migration version."""
        async with self._pool.connection() as connection:
            return max(await _applied_versions(connection), default=0)

    @_retry_once_on_conflict
    async def get_or_create(self, new: NewAction) -> ActionRow:
        """Insert a PENDING row (plus `intent_recorded`) unless it exists; return it."""
        async with self._transaction() as connection:
            now = _now()
            cursor = await connection.execute(
                "INSERT INTO oncer_actions (action_id, action_type, connector,"
                " business_keys, payload_hash, payload, mode, status, attempts,"
                " created_at, updated_at)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 0, %s, %s)"
                " ON CONFLICT (action_id) DO NOTHING",
                (
                    new.action_id,
                    new.action_type,
                    new.connector,
                    _jsonb(new.business_keys),
                    new.payload_hash,
                    _jsonb(new.payload),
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
                await _insert_event(
                    connection, new.action_id, EventType.INTENT_RECORDED, intent, now
                )
            return await _fetch_action(connection, new.action_id)

    async def get(self, action_id: str) -> ActionRow:
        """Return one action, or raise ActionNotFoundError."""
        async with self._pool.connection() as connection:
            return await _fetch_action(connection, action_id)

    @_retry_once_on_conflict
    async def replace_payload(
        self,
        action_id: str,
        payload_hash: str,
        payload: RedactedJson | None,
        owner: str | None = None,
    ) -> ActionRow:
        """Give a FAILED action a new payload and log `payload_replaced`."""
        async with self._transaction() as connection:
            current = await _fetch_action(connection, action_id, lock=True)
            await _ensure_lease_owner(connection, action_id, owner)
            # Only FAILED: nothing happened externally, so the old intent is moot.
            if current.status is not Status.FAILED:
                raise StatusConflictError(
                    f"{action_id} is {current.status}; only FAILED actions"
                    " may get a new payload"
                )
            now = _now()
            await connection.execute(
                "UPDATE oncer_actions SET payload_hash = %s, payload = %s,"
                " updated_at = %s WHERE action_id = %s",
                (payload_hash, _jsonb(payload), now, action_id),
            )
            hashes = redact(
                {
                    "old_payload_hash": current.payload_hash,
                    "new_payload_hash": payload_hash,
                },
                (),
            )
            await _insert_event(
                connection, action_id, EventType.PAYLOAD_REPLACED, hashes, now
            )
            return await _fetch_action(connection, action_id)

    @_retry_once_on_conflict
    async def transition(
        self,
        action_id: str,
        from_: Set[Status],
        to: Status,
        patch: ActionPatch,
        owner: str | None = None,
    ) -> ActionRow:
        """Atomically move an action to `to` and log `status_changed`."""
        async with self._transaction() as connection:
            current = (await _fetch_action(connection, action_id, lock=True)).status
            await _ensure_lease_owner(connection, action_id, owner)
            if current not in from_:
                expected = ", ".join(sorted(from_))
                raise StatusConflictError(
                    f"{action_id} is {current}, expected one of: {expected}"
                )
            ensure_edge_allowed(current, to)
            now = _now()
            assignments, values = _patch_assignments(patch)
            await connection.execute(
                "UPDATE oncer_actions SET status = %s, updated_at = %s,"
                f" attempts = attempts + %s{assignments} WHERE action_id = %s",
                (to.value, now, int(patch.increment_attempts), *values, action_id),
            )
            change = redact({"from": current.value, "to": to.value}, ())
            await _insert_event(
                connection, action_id, EventType.STATUS_CHANGED, change, now
            )
            return await _fetch_action(connection, action_id)

    @_retry_once_on_conflict
    async def append_event(self, event: NewEvent) -> None:
        """Append one event to an existing action's log."""
        async with self._transaction() as connection:
            await _fetch_action(connection, event.action_id)
            await _insert_event(
                connection, event.action_id, event.type, event.data, _now()
            )

    async def list(self, filter: ListFilter) -> builtins.list[ActionRow]:
        """Return actions matching `filter`, newest first."""
        conditions: builtins.list[str] = []
        values: builtins.list[object] = []
        if filter.status is not None:
            conditions.append("status = %s")
            values.append(filter.status.value)
        if filter.connector is not None:
            conditions.append("connector = %s")
            values.append(filter.connector)
        if filter.action_type is not None:
            conditions.append("action_type = %s")
            values.append(filter.action_type)
        if filter.since is not None:
            conditions.append("created_at >= %s")
            values.append(filter.since)
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                f"SELECT * FROM oncer_actions{where}"
                " ORDER BY created_at DESC, action_id LIMIT %s",
                (*values, filter.limit),
            )
            rows = await cursor.fetchall()
        return [_action_from_row(row) for row in rows]

    @_retry_once_on_conflict
    async def acquire_leases(
        self,
        action_id: str,
        shared_keys: Sequence[str],
        owner: str,
        ttl: float,
    ) -> LeaseOutcome:
        """Take the action's lease and every shared lease, all or nothing."""
        try:
            async with self._transaction() as connection:
                current = await _fetch_action(connection, action_id, lock=True)
                now = await _database_now(connection)
                expires_at = now + timedelta(seconds=ttl)
                for key in sorted({action_id, *shared_keys}):
                    if not await _take_lease(connection, key, owner, now, expires_at):
                        raise _Busy(
                            "action_busy" if key == action_id else "shared_busy"
                        )
                if current.status is Status.IN_FLIGHT:
                    # A live lease would have made us busy, so its worker is gone.
                    await _recover(connection, action_id)
                acquired = redact(
                    {
                        "owner": owner,
                        "expires_at": format_timestamp(expires_at),
                        "shared_keys": builtins.list(shared_keys),
                    },
                    (),
                )
                await _insert_event(
                    connection, action_id, EventType.LEASE_ACQUIRED, acquired, _now()
                )
                return "acquired"
        except _Busy as busy:
            return busy.outcome

    @_retry_once_on_conflict
    async def renew_leases(
        self,
        action_id: str,
        shared_keys: Sequence[str],
        owner: str,
        ttl: float,
    ) -> bool:
        """Extend leases `owner` still holds; False (and no change) if any was lost."""
        keys = sorted({action_id, *shared_keys})
        async with self._transaction() as connection:
            held = await _lock_leases(connection, keys, owner)
            if len(held) != len(keys):
                return False
            await connection.execute(
                "UPDATE oncer_leases"
                " SET expires_at = clock_timestamp() + make_interval(secs => %s)"
                " WHERE key = ANY(%s)",
                (ttl, keys),
            )
            return True

    @_retry_once_on_conflict
    async def release_leases(
        self, action_id: str, shared_keys: Sequence[str], owner: str
    ) -> None:
        """Drop the leases `owner` holds; writes `lease_released` for the action."""
        keys = sorted({action_id, *shared_keys})
        async with self._transaction() as connection:
            held = await _lock_leases(connection, keys, owner)
            if not held:
                return
            await connection.execute(
                "DELETE FROM oncer_leases WHERE key = ANY(%s)", (held,)
            )
            if await _action_exists(connection, action_id):
                released = redact({"owner": owner}, ())
                await _insert_event(
                    connection, action_id, EventType.LEASE_RELEASED, released, _now()
                )

    @_retry_once_on_conflict
    async def recover_expired(self) -> builtins.list[str]:
        """Move IN_FLIGHT actions with an expired or missing lease to UNKNOWN."""
        async with self._transaction() as connection:
            # SKIP LOCKED: an action locked right now has a live worker on it.
            cursor = await connection.execute(
                "SELECT action_id FROM oncer_actions WHERE status = %s"
                " ORDER BY action_id FOR NO KEY UPDATE SKIP LOCKED",
                (Status.IN_FLIGHT.value,),
            )
            candidates = [row["action_id"] for row in await cursor.fetchall()]
            now = await _database_now(connection)
            stuck = [
                action_id
                for action_id in candidates
                if not await _live_lease(connection, action_id, now)
            ]
            for action_id in stuck:
                await _recover(connection, action_id)
            # Deleting expired leases makes their old owners' fenced writes fail.
            await connection.execute(
                "DELETE FROM oncer_leases WHERE key IN (SELECT key FROM oncer_leases"
                " WHERE expires_at <= %s ORDER BY key FOR UPDATE SKIP LOCKED)",
                (now,),
            )
            return stuck

    @_retry_once_on_conflict
    async def record_shadow_issue(self, issue: NewShadowIssue) -> None:
        """Record a shadow-mode problem that has no action ID."""
        async with self._transaction() as connection:
            await connection.execute(
                "INSERT INTO oncer_shadow_issues"
                " (at, action_type, connector, issue, error_type)"
                " VALUES (%s, %s, %s, %s, %s)",
                (
                    _now(),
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
        values: builtins.list[object] = []
        if filter.since is not None:
            where = " WHERE at >= %s"
            values.append(filter.since)
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                f"SELECT * FROM oncer_shadow_issues{where} ORDER BY id DESC LIMIT %s",
                (*values, filter.limit),
            )
            rows = await cursor.fetchall()
        return [
            ShadowIssue(
                id=row["id"],
                at=_utc(row["at"]),
                action_type=row["action_type"],
                connector=row["connector"],
                issue=row["issue"],
                error_type=row["error_type"],
            )
            for row in rows
        ]

    async def events(self, action_id: str) -> builtins.list[ActionEvent]:
        """Return an action's events in the order they were written."""
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                "SELECT * FROM oncer_events WHERE action_id = %s ORDER BY id",
                (action_id,),
            )
            rows = await cursor.fetchall()
        return [_event_from_row(row) for row in rows]

    async def find_events(self, filter: EventFilter) -> builtins.list[ActionEvent]:
        """Return events of any action matching `filter`, oldest first."""
        conditions: builtins.list[str] = []
        values: builtins.list[object] = []
        if filter.since is not None:
            conditions.append("at >= %s")
            values.append(filter.since)
        if filter.types:
            conditions.append("type = ANY(%s)")
            values.append([event_type.value for event_type in filter.types])
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                f"SELECT * FROM oncer_events{where} ORDER BY id LIMIT %s",
                (*values, filter.limit),
            )
            rows = await cursor.fetchall()
        return [_event_from_row(row) for row in rows]

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[Connection]:
        async with self._pool.connection() as connection, connection.transaction():
            yield connection

    async def close(self) -> None:
        """Close every pooled connection."""
        await self._pool.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()


async def apply_migrations(
    connection: Connection, migrations: Sequence[Migration]
) -> int:
    """Apply pending migrations in one transaction; return the resulting version."""
    async with connection.transaction():
        # Transaction-scoped, so it also works behind a pooler in transaction mode;
        # concurrent openers queue here instead of applying a migration twice.
        await connection.execute(
            "SELECT pg_advisory_xact_lock(%s)", (_MIGRATION_LOCK_ID,)
        )
        await connection.execute(_CREATE_MIGRATIONS_TABLE)
        applied = await _applied_versions(connection)
        reject_unknown_versions(applied, migrations)
        for migration in migrations:
            if migration.version not in applied:
                await _apply_one(connection, migration)
                applied.add(migration.version)
    return max(applied, default=0)


async def _apply_one(connection: Connection, migration: Migration) -> None:
    # Without parameters psycopg sends the script as one simple query, so several
    # statements (and function bodies) run as written.
    await connection.execute(migration.sql)
    await connection.execute(
        "INSERT INTO oncer_schema_migrations (version, name, applied_at)"
        " VALUES (%s, %s, %s)",
        (migration.version, migration.name, _now()),
    )


async def _applied_versions(connection: Connection) -> set[int]:
    cursor = await connection.execute("SELECT version FROM oncer_schema_migrations")
    return {int(row["version"]) for row in await cursor.fetchall()}


async def _fetch_action(
    connection: Connection, action_id: str, *, lock: bool = False
) -> ActionRow:
    suffix = " FOR NO KEY UPDATE" if lock else ""
    cursor = await connection.execute(
        f"SELECT * FROM oncer_actions WHERE action_id = %s{suffix}", (action_id,)
    )
    row = await cursor.fetchone()
    if row is None:
        raise ActionNotFoundError(f"no ledger row for {action_id}")
    return _action_from_row(row)


async def _action_exists(connection: Connection, action_id: str) -> bool:
    cursor = await connection.execute(
        "SELECT 1 FROM oncer_actions WHERE action_id = %s", (action_id,)
    )
    return await cursor.fetchone() is not None


async def _database_now(connection: Connection) -> datetime:
    cursor = await connection.execute("SELECT clock_timestamp() AS now")
    (row,) = await cursor.fetchall()
    return _utc(row["now"])


async def _take_lease(
    connection: Connection,
    key: str,
    owner: str,
    now: datetime,
    expires_at: datetime,
) -> bool:
    # One statement: concurrent takers of a new key queue on its unique index.
    cursor = await connection.execute(
        "INSERT INTO oncer_leases (key, owner, expires_at) VALUES (%s, %s, %s)"
        " ON CONFLICT (key) DO UPDATE"
        " SET owner = excluded.owner, expires_at = excluded.expires_at"
        " WHERE oncer_leases.owner = excluded.owner"
        " OR oncer_leases.expires_at <= %s",
        (key, owner, expires_at, now),
    )
    return cursor.rowcount == 1


async def _lock_leases(
    connection: Connection, keys: builtins.list[str], owner: str
) -> builtins.list[str]:
    cursor = await connection.execute(
        "SELECT key FROM oncer_leases WHERE key = ANY(%s) AND owner = %s"
        " ORDER BY key FOR UPDATE",
        (keys, owner),
    )
    return [row["key"] for row in await cursor.fetchall()]


async def _live_lease(connection: Connection, key: str, now: datetime) -> bool:
    # Locking the lease too: a renewal that committed after `now` was read wins.
    cursor = await connection.execute(
        "SELECT expires_at FROM oncer_leases WHERE key = %s FOR UPDATE", (key,)
    )
    row = await cursor.fetchone()
    return row is not None and _utc(row["expires_at"]) > now


async def _ensure_lease_owner(
    connection: Connection, action_id: str, owner: str | None
) -> None:
    if owner is None:
        return
    # A takeover can't interleave: it locks the action row, which the caller holds.
    # FOR SHARE keeps recovery from deleting this lease until the write commits.
    cursor = await connection.execute(
        "SELECT owner FROM oncer_leases WHERE key = %s FOR SHARE", (action_id,)
    )
    row = await cursor.fetchone()
    # Expiry alone isn't checked: until someone takes over or recovery runs,
    # nobody else can have written, so the original owner may still write.
    if row is None or row["owner"] != owner:
        raise LeaseLostError(f"{action_id}: lease no longer held by this worker")


async def _recover(connection: Connection, action_id: str) -> None:
    target = next_status(Status.IN_FLIGHT, Trigger.LEASE_EXPIRED)
    now = _now()
    await connection.execute(
        "UPDATE oncer_actions SET status = %s, updated_at = %s WHERE action_id = %s",
        (target.value, now, action_id),
    )
    change = redact(
        {
            "from": Status.IN_FLIGHT.value,
            "to": target.value,
            "reason": Trigger.LEASE_EXPIRED.value,
        },
        (),
    )
    await _insert_event(connection, action_id, EventType.STATUS_CHANGED, change, now)


async def _insert_event(
    connection: Connection,
    action_id: str,
    event_type: EventType,
    data: RedactedJson | None,
    at: datetime,
) -> None:
    await connection.execute(
        "INSERT INTO oncer_events (action_id, at, type, data) VALUES (%s, %s, %s, %s)",
        (action_id, at, event_type.value, _jsonb(data)),
    )


def _now() -> datetime:
    # Row and event timestamps come from this process's clock, as in SQLite;
    # only lease expiry uses the database's clock.
    return datetime.now(UTC)


def _utc(moment: datetime) -> datetime:
    return moment.astimezone(UTC)


def _jsonb(data: RedactedJson | None) -> Jsonb | None:
    return None if data is None else Jsonb(data.value)


def _patch_assignments(patch: ActionPatch) -> tuple[str, builtins.list[object]]:
    changes: dict[str, object] = {}
    if patch.external_ref is not None:
        changes["external_ref"] = patch.external_ref
    if patch.evidence is not None:
        changes["evidence"] = Jsonb(patch.evidence.value)
    if patch.shadow_findings is not None:
        changes["shadow_findings"] = Jsonb(patch.shadow_findings.value)
    if patch.last_error is not None:
        changes["last_error"] = patch.last_error.value
    if patch.resolved_by is not None:
        changes["resolved_by"] = patch.resolved_by
    # Column names come from the fixed list above, never from input.
    assignments = "".join(f", {column} = %s" for column in changes)
    return assignments, builtins.list(changes.values())


def _action_from_row(row: DictRow) -> ActionRow:
    return ActionRow(
        action_id=row["action_id"],
        action_type=row["action_type"],
        connector=row["connector"],
        business_keys=row["business_keys"],
        payload_hash=row["payload_hash"],
        payload=row["payload"],
        mode=row["mode"],
        status=row["status"],
        attempts=row["attempts"],
        external_ref=row["external_ref"],
        evidence=row["evidence"],
        shadow_findings=row["shadow_findings"],
        last_error=row["last_error"],
        created_at=_utc(row["created_at"]),
        updated_at=_utc(row["updated_at"]),
        resolved_by=row["resolved_by"],
    )


def _event_from_row(row: DictRow) -> ActionEvent:
    return ActionEvent(
        id=row["id"],
        action_id=row["action_id"],
        at=_utc(row["at"]),
        type=parse_event_type(row["type"]),
        data=row["data"],
    )
