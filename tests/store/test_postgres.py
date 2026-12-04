"""Postgres-only behaviour: migrations, the database clock, URLs and pooler options.

The shared behaviour is in test_store_contract.py, which runs on both stores.
"""

import asyncio
import contextlib
import logging
import random
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from postgres_support import requires_postgres
from secret_samples import SECRETS, VISIBLE_MARKER, write_everything

from oncer.core.errors import LeaseLostError, StatusConflictError
from oncer.core.models import ActionPatch, EventType, Mode, NewAction
from oncer.core.redact import redact
from oncer.core.status import Status
from oncer.core.timestamps import parse_timestamp
from oncer.store import MigrationError, StoreError
from oncer.store import postgres as postgres_store
from oncer.store.postgres import Connection, PostgresStore
from oncer.store.urls import mask_text, mask_url, split_postgres_url

pytestmark = requires_postgres


async def run_sql(url: str, query: str) -> list[tuple[object, ...]]:
    async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
        cursor = await conn.execute(query.encode())
        return await cursor.fetchall() if cursor.description else []


def new_action(action_id: str) -> NewAction:
    return NewAction(
        action_id=action_id,
        action_type="crm.create_contact",
        connector="crm",
        business_keys=redact({"id": action_id}, ()),
        payload_hash="h",
        mode=Mode.ENFORCE,
    )


async def test_open_applies_migrations_once(postgres_url: str) -> None:
    async with await PostgresStore.open(postgres_url) as store:
        assert await store.schema_version() == 3
    async with await PostgresStore.open(postgres_url) as store:
        assert await store.schema_version() == 3
    rows = await run_sql(
        postgres_url, "SELECT version, name FROM oncer_schema_migrations ORDER BY 1"
    )
    assert rows == [(1, "initial"), (2, "shadow_issues"), (3, "events_at_index")]


async def test_concurrent_openers_apply_migrations_exactly_once(
    postgres_url: str,
) -> None:
    stores = await asyncio.gather(*(PostgresStore.open(postgres_url) for _ in range(8)))
    for store in stores:
        await store.close()
    rows = await run_sql(postgres_url, "SELECT count(*) FROM oncer_schema_migrations")
    assert rows == [(3,)]


async def test_refuses_a_database_from_a_newer_oncer(postgres_url: str) -> None:
    async with await PostgresStore.open(postgres_url):
        pass
    await run_sql(
        postgres_url,
        "INSERT INTO oncer_schema_migrations VALUES (99, 'future', now())",
    )
    with pytest.raises(MigrationError, match=r"\[99\]"):
        await PostgresStore.open(postgres_url)


async def test_events_are_append_only(postgres_url: str) -> None:
    async with await PostgresStore.open(postgres_url) as store:
        await store.get_or_create(new_action("act_1"))
    for statement in (
        "UPDATE oncer_events SET type = 'x'",
        "DELETE FROM oncer_events",
        "TRUNCATE oncer_events",
    ):
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            await run_sql(postgres_url, statement)


async def test_lease_expiry_follows_the_database_clock(postgres_url: str) -> None:
    async with await PostgresStore.open(postgres_url) as store:
        await store.get_or_create(new_action("act_1"))
        [(before,)] = await run_sql(postgres_url, "SELECT clock_timestamp()")
        await store.acquire_leases("act_1", [], "w1", 60.0)
        [(after,)] = await run_sql(postgres_url, "SELECT clock_timestamp()")
        acquired = (await store.events("act_1"))[-1]

    assert isinstance(before, datetime)
    assert isinstance(after, datetime)
    assert isinstance(acquired.data, dict)
    expires_at = parse_timestamp(str(acquired.data["expires_at"]))
    ttl = timedelta(seconds=60)
    assert before + ttl <= expires_at <= after + ttl
    [(stored,)] = await run_sql(postgres_url, "SELECT expires_at FROM oncer_leases")
    assert stored == expires_at


async def test_this_machines_clock_does_not_decide_expiry(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A worker whose clock runs an hour fast must not take over a live lease.
    real_now = datetime.now

    class FastDatetime(datetime):
        @classmethod
        def now(cls, tz: object = None) -> "FastDatetime":
            moment = real_now(UTC) + timedelta(hours=1)
            return cls.fromtimestamp(moment.timestamp(), UTC)

    async with await PostgresStore.open(postgres_url) as store:
        await store.get_or_create(new_action("act_1"))
        await store.acquire_leases("act_1", [], "w1", 60.0)
        monkeypatch.setattr("oncer.store.postgres.datetime", FastDatetime)
        assert await store.acquire_leases("act_1", [], "w2", 60.0) == "action_busy"
        assert await store.recover_expired() == []


async def test_prepared_statements_can_be_turned_off(postgres_url: str) -> None:
    for url, options in [
        (f"{postgres_url}&prepared_statements=false", {}),
        (postgres_url, {"prepared_statements": False}),
    ]:
        async with await PostgresStore.open(url, **options) as store:
            async with store._pool.connection() as connection:
                assert connection.prepare_threshold is None
            # Enough repeats that psycopg would otherwise have prepared them.
            for _ in range(8):
                await store.get_or_create(new_action("act_1"))
    async with await PostgresStore.open(postgres_url) as store:
        async with store._pool.connection() as connection:
            assert connection.prepare_threshold is not None


def test_prepared_statements_url_option() -> None:
    base = "postgresql://u@h/db?sslmode=require"
    assert split_postgres_url(base) == (base, True)
    assert split_postgres_url(base + "&prepared_statements=FALSE") == (base, False)
    assert split_postgres_url(base + "&prepared_statements=true") == (base, True)
    with pytest.raises(ValueError, match="true or false"):
        split_postgres_url(base + "&prepared_statements=maybe")
    with pytest.raises(ValueError, match="not a Postgres URL"):
        split_postgres_url("mysql://u:hunter2@h/db")


def test_passwords_are_masked_in_urls_and_messages() -> None:
    url = "postgresql://jay:hunter2@db.example.com:6543/app?password=s3cret&x=1"
    assert mask_url(url) == (
        "postgresql://jay:***@db.example.com:6543/app?password=***&x=1"
    )
    assert mask_url("postgres://h/db") == "postgres://h/db"
    assert mask_text("auth hunter2 and s3cret failed", url) == (
        "auth *** and *** failed"
    )


async def test_connection_errors_never_show_the_password(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    url = "postgresql://nobody:hunter2-password@127.0.0.1:1/nowhere?connect_timeout=2"
    with pytest.raises(StoreError) as raised:
        await PostgresStore.open(url)
    assert "nobody:***@127.0.0.1:1" in str(raised.value)
    assert "hunter2" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None or "hunter2" not in repr(
        raised.value.__context__
    )
    assert "hunter2" not in caplog.text


async def test_no_secret_reaches_the_database(postgres_url: str) -> None:
    async with await PostgresStore.open(postgres_url) as store:
        await write_everything(store)
    tables = await run_sql(
        postgres_url,
        "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()",
    )
    dump = ""
    for (table,) in tables:
        dump += repr(await run_sql(postgres_url, f"SELECT * FROM {table}"))
    assert VISIBLE_MARKER in dump
    for secret in SECRETS:
        assert secret not in dump, secret


async def test_busy_workers_never_deadlock(postgres_url: str) -> None:
    """Many workers racing on overlapping leases, writes and recovery."""
    actions = [f"act_{n}" for n in range(4)]
    shared = ["res_a", "res_b", "res_c"]
    async with await PostgresStore.open(postgres_url) as store:
        for action_id in actions:
            await store.get_or_create(new_action(action_id))

        async def worker(name: str, seed: int) -> None:
            rng = random.Random(seed)
            for _ in range(25):
                action_id = rng.choice(actions)
                keys = rng.sample(shared, rng.randint(0, 3))
                outcome = await store.acquire_leases(action_id, keys, name, 0.05)
                if outcome != "acquired":
                    await store.recover_expired()
                    continue
                await store.renew_leases(action_id, keys, name, 0.05)
                row = await store.get(action_id)
                target = {
                    Status.PENDING: Status.IN_FLIGHT,
                    Status.IN_FLIGHT: Status.UNKNOWN,
                    Status.UNKNOWN: Status.FAILED,
                    Status.FAILED: Status.IN_FLIGHT,
                }.get(row.status)
                if target is not None:
                    # A takeover may have moved the action or taken the lease.
                    with contextlib.suppress(LeaseLostError, StatusConflictError):
                        await store.transition(
                            action_id, {row.status}, target, ActionPatch(), owner=name
                        )
                if rng.random() < 0.7:
                    await store.release_leases(action_id, keys, name)

        await asyncio.wait_for(
            asyncio.gather(*(worker(f"w{n}", n) for n in range(12))), timeout=60
        )
        for action_id in actions:
            events = await store.events(action_id)
            assert events[0].type is EventType.INTENT_RECORDED


async def test_lease_rows_are_always_locked_in_key_order(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every transaction locking several lease rows must take them in key order."""
    taken: list[str] = []
    locked: list[list[str]] = []
    take_lease = postgres_store._take_lease
    lock_leases = postgres_store._lock_leases

    async def recording_take(
        connection: Connection, key: str, owner: str, now: datetime, until: datetime
    ) -> bool:
        taken.append(key)
        return await take_lease(connection, key, owner, now, until)

    async def recording_lock(
        connection: Connection, keys: list[str], owner: str
    ) -> list[str]:
        locked.append(keys)
        return await lock_leases(connection, keys, owner)

    monkeypatch.setattr(postgres_store, "_take_lease", recording_take)
    monkeypatch.setattr(postgres_store, "_lock_leases", recording_lock)
    shared = ["res_c", "res_a", "res_b", "res_a"]
    async with await PostgresStore.open(postgres_url) as store:
        # An ID that sorts after the shared keys, so action-first isn't enough.
        await store.get_or_create(new_action("zz_action"))
        await store.acquire_leases("zz_action", shared, "w1", 30.0)
        await store.renew_leases("zz_action", shared, "w1", 30.0)
        await store.release_leases("zz_action", shared, "w1")

    expected = ["res_a", "res_b", "res_c", "zz_action"]
    assert taken == expected
    assert locked == [expected, expected]


@pytest.mark.parametrize(
    "conflict", [psycopg.errors.DeadlockDetected, psycopg.errors.SerializationFailure]
)
async def test_a_conflict_aborted_transaction_is_retried_once(
    postgres_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    conflict: type[Exception],
) -> None:
    calls = 0
    take_lease = postgres_store._take_lease

    async def conflicts_once(
        connection: Connection, key: str, owner: str, now: datetime, until: datetime
    ) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise conflict("injected")
        return await take_lease(connection, key, owner, now, until)

    caplog.set_level(logging.WARNING, "oncer")
    async with await PostgresStore.open(postgres_url) as store:
        await store.get_or_create(new_action("act_1"))
        monkeypatch.setattr(postgres_store, "_take_lease", conflicts_once)
        assert await store.acquire_leases("act_1", [], "w1", 30.0) == "acquired"
        acquired = [
            e for e in await store.events("act_1") if e.type is EventType.LEASE_ACQUIRED
        ]

    assert calls == 2
    assert len(acquired) == 1  # the aborted attempt left nothing behind
    assert f"retrying a Postgres transaction after {conflict.__name__}" in caplog.text


async def test_a_second_conflict_is_raised(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    async def always_conflicts(*args: object) -> bool:
        nonlocal calls
        calls += 1
        raise psycopg.errors.DeadlockDetected("injected")

    async with await PostgresStore.open(postgres_url) as store:
        await store.get_or_create(new_action("act_1"))
        monkeypatch.setattr(postgres_store, "_take_lease", always_conflicts)
        with pytest.raises(psycopg.errors.DeadlockDetected):
            await store.acquire_leases("act_1", [], "w1", 30.0)
    assert calls == 2


async def test_other_errors_are_not_retried(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    async def breaks(*args: object) -> bool:
        nonlocal calls
        calls += 1
        raise psycopg.errors.QueryCanceled("injected")

    async with await PostgresStore.open(postgres_url) as store:
        await store.get_or_create(new_action("act_1"))
        monkeypatch.setattr(postgres_store, "_take_lease", breaks)
        with pytest.raises(psycopg.errors.QueryCanceled):
            await store.acquire_leases("act_1", [], "w1", 30.0)
        with pytest.raises(LeaseLostError):
            await store.transition(
                "act_1", {Status.PENDING}, Status.IN_FLIGHT, ActionPatch(), owner="w9"
            )
    assert calls == 1
