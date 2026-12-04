from importlib.resources import files
from pathlib import Path

import pytest

from oncer.store import MigrationError
from oncer.store.migrate import (
    load_migrations,
    load_sqlite_migrations,
    split_sql_statements,
    sqlite_migrations_directory,
)


def test_bundled_migrations_are_found_via_importlib_resources() -> None:
    initial = files("oncer.store") / "migrations" / "sqlite" / "0001_initial.sql"
    assert initial.is_file()
    assert sqlite_migrations_directory().joinpath("0001_initial.sql").is_file()


def test_loads_bundled_sqlite_migrations_in_order() -> None:
    migrations = load_sqlite_migrations()
    assert [(m.version, m.name) for m in migrations] == [
        (1, "initial"),
        (2, "shadow_issues"),
        (3, "events_at_index"),
    ]
    assert "CREATE TABLE oncer_actions" in migrations[0].sql


def test_rejects_gaps_in_versions(tmp_path: Path) -> None:
    (tmp_path / "0001_first.sql").write_text("SELECT 1;\n")
    (tmp_path / "0003_third.sql").write_text("SELECT 1;\n")
    with pytest.raises(MigrationError, match="no gaps"):
        load_migrations(tmp_path)


def test_rejects_badly_named_sql_files(tmp_path: Path) -> None:
    (tmp_path / "initial.sql").write_text("SELECT 1;\n")
    with pytest.raises(MigrationError, match="0001_name.sql"):
        load_migrations(tmp_path)


def test_ignores_files_that_are_not_sql(tmp_path: Path) -> None:
    (tmp_path / "0001_first.sql").write_text("SELECT 1;\n")
    (tmp_path / "README.md").write_text("notes\n")
    assert [m.version for m in load_migrations(tmp_path)] == [1]


def test_split_keeps_trigger_bodies_whole() -> None:
    sql = (
        "-- leading comment\n"
        "CREATE TABLE t (x INTEGER);\n"
        "CREATE TRIGGER t_no_delete BEFORE DELETE ON t\n"
        "BEGIN\n"
        "    SELECT RAISE(ABORT, 'no');\n"
        "END;\n"
        "-- trailing comment\n"
    )
    statements = split_sql_statements(sql)
    assert len(statements) == 2
    assert statements[1].startswith("CREATE TRIGGER")
    assert statements[1].endswith("END;")


def test_split_rejects_an_incomplete_final_statement() -> None:
    with pytest.raises(MigrationError, match="incomplete"):
        split_sql_statements(
            "CREATE TABLE t (x INTEGER);\nCREATE TABLE u (y INTEGER)\n"
        )
