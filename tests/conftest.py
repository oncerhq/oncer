import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import closing
from pathlib import Path

import pytest
from fakes import FakeClock
from hypothesis import settings

from oncer.store import SqliteStore

# Per-example deadlines make property tests flaky on slow CI machines.
settings.register_profile("oncer", deadline=None)
settings.load_profile("oncer")


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "oncer.db"


@pytest.fixture
async def store(db_path: Path, clock: FakeClock) -> AsyncIterator[SqliteStore]:
    """A store whose leases expire by `clock`, so tests move time by hand."""
    opened = await SqliteStore.open(db_path, clock=clock)
    yield opened
    await opened.close()


@pytest.fixture
def inspector(store: SqliteStore, db_path: Path) -> Iterator[sqlite3.Connection]:
    """A separate plain connection to the store's file, to check what was written."""
    with closing(sqlite3.connect(db_path, isolation_level=None)) as connection:
        yield connection


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()
