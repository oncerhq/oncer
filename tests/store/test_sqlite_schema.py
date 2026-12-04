import sqlite3
from typing import Any

import pytest

from oncer.store import SqliteStore

NOW = "2026-12-02T10:00:00.000000Z"

ACTION_COLUMNS = [
    "action_id",
    "action_type",
    "connector",
    "business_keys",
    "payload_hash",
    "payload",
    "mode",
    "status",
    "attempts",
    "external_ref",
    "evidence",
    "shadow_findings",
    "last_error",
    "created_at",
    "updated_at",
    "resolved_by",
]


def columns(connection: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]


def schema_names(connection: sqlite3.Connection, kind: str) -> set[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = ? AND name NOT LIKE 'sqlite_%'",
        (kind,),
    )
    return {row[0] for row in rows}


def insert_action(connection: sqlite3.Connection, **overrides: Any) -> None:
    row: dict[str, Any] = {
        "action_id": "act_test",
        "action_type": "demo.create",
        "connector": "demo",
        "business_keys": '{"email": "a@example.com"}',
        "payload_hash": "hash",
        "mode": "enforce",
        "status": "PENDING",
        "attempts": 0,
        "created_at": NOW,
        "updated_at": NOW,
    }
    row.update(overrides)
    names = ", ".join(row)
    placeholders = ", ".join("?" for _ in row)
    connection.execute(
        f"INSERT INTO oncer_actions ({names}) VALUES ({placeholders})",
        tuple(row.values()),
    )


def insert_event(
    connection: sqlite3.Connection, event_type: str = "intent_recorded"
) -> None:
    connection.execute(
        "INSERT INTO oncer_events (action_id, at, type, data)"
        " VALUES ('act_test', ?, ?, '{}')",
        (NOW, event_type),
    )


def test_creates_all_ledger_tables(inspector: sqlite3.Connection) -> None:
    assert schema_names(inspector, "table") == {
        "oncer_actions",
        "oncer_events",
        "oncer_leases",
        "oncer_schema_migrations",
        "oncer_shadow_issues",
    }


def test_actions_table_has_exactly_the_documented_columns(
    inspector: sqlite3.Connection,
) -> None:
    assert columns(inspector, "oncer_actions") == ACTION_COLUMNS


def test_events_and_leases_tables_have_the_documented_columns(
    inspector: sqlite3.Connection,
) -> None:
    assert columns(inspector, "oncer_events") == [
        "id",
        "action_id",
        "at",
        "type",
        "data",
    ]
    assert columns(inspector, "oncer_leases") == ["key", "owner", "expires_at"]
    assert columns(inspector, "oncer_shadow_issues") == [
        "id",
        "at",
        "action_type",
        "connector",
        "issue",
        "error_type",
    ]


def test_creates_expected_indexes_and_triggers(inspector: sqlite3.Connection) -> None:
    assert schema_names(inspector, "index") == {
        "oncer_actions_status_idx",
        "oncer_actions_connector_idx",
        "oncer_actions_created_at_idx",
        "oncer_events_action_id_idx",
        "oncer_events_at_idx",
        "oncer_leases_expires_at_idx",
        "oncer_shadow_issues_at_idx",
    }
    assert schema_names(inspector, "trigger") == {
        "oncer_events_no_update",
        "oncer_events_no_delete",
    }


def test_accepts_a_valid_action(inspector: sqlite3.Connection) -> None:
    insert_action(inspector)
    assert inspector.execute("SELECT status FROM oncer_actions").fetchall() == [
        ("PENDING",)
    ]


@pytest.mark.parametrize(
    "bad_value",
    [
        {"status": "DONE"},
        {"status": "committed"},
        {"mode": "dry_run"},
        {"attempts": -1},
        {"attempts": "one"},
    ],
)
def test_rejects_invalid_action_values(
    inspector: sqlite3.Connection, bad_value: dict[str, Any]
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        insert_action(inspector, **bad_value)


@pytest.mark.parametrize(
    "event_type", ["intent_recorded", "needs_human", "added_later"]
)
def test_event_type_is_not_constrained_by_the_database(
    inspector: sqlite3.Connection, event_type: str
) -> None:
    insert_action(inspector)
    insert_event(inspector, event_type)


@pytest.mark.parametrize(
    "statement",
    ["UPDATE oncer_events SET type = 'changed'", "DELETE FROM oncer_events"],
)
def test_events_are_append_only(inspector: sqlite3.Connection, statement: str) -> None:
    insert_action(inspector)
    insert_event(inspector)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        inspector.execute(statement)


async def test_events_must_reference_an_existing_action(store: SqliteStore) -> None:
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        await store._connection.execute(
            "INSERT INTO oncer_events (action_id, at, type)"
            " VALUES ('act_missing', ?, 'x')",
            (NOW,),
        )


def test_lease_keys_are_unique(inspector: sqlite3.Connection) -> None:
    insert_lease = "INSERT INTO oncer_leases (key, owner, expires_at) VALUES (?, ?, ?)"
    inspector.execute(insert_lease, ("account:demo:ana", "worker-1", NOW))
    with pytest.raises(sqlite3.IntegrityError):
        inspector.execute(insert_lease, ("account:demo:ana", "worker-2", NOW))
