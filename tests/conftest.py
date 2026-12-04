import asyncio
import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import closing
from pathlib import Path

import pytest
from cli_support import CliResult, CliRunner
from demo_crm_support import logged_in_browser
from fakes import FakeClock
from hypothesis import settings
from playwright.async_api import BrowserContext
from postgres_support import POSTGRES_URL, fresh_schema

from apps.demo_crm.server import running_crm
from oncer.cli import main
from oncer.store import SqliteStore

# Per-example deadlines make property tests flaky on slow CI machines.
settings.register_profile("oncer", deadline=None)
settings.load_profile("oncer")


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-slow", action="store_true", help="also run tests marked slow"
    )


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    if config.getoption("--run-slow"):
        return
    skip = pytest.mark.skip(reason="slow: run with --run-slow")
    for item in items:
        if "slow" in item.keywords:
            item.add_marker(skip)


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


@pytest.fixture
async def postgres_url() -> AsyncIterator[str]:
    """A Postgres store URL backed by a fresh schema (skips without Postgres)."""
    if not POSTGRES_URL:
        pytest.skip("set ONCER_TEST_POSTGRES_URL to run against Postgres")
    async with fresh_schema() as url:
        yield url


@pytest.fixture(params=["sqlite", "postgres"])
async def store_url(
    request: pytest.FixtureRequest, db_path: Path
) -> AsyncIterator[str]:
    """A store URL for each backend; the Postgres one skips without Postgres."""
    if request.param == "sqlite":
        yield f"sqlite:///{db_path}"
        return
    if not POSTGRES_URL:
        pytest.skip("set ONCER_TEST_POSTGRES_URL to run against Postgres")
    async with fresh_schema() as url:
        yield url


@pytest.fixture
def crm(tmp_path: Path) -> Iterator[str]:
    """Base URL of a fresh demo CRM, with its own database."""
    with running_crm(tmp_path / "crm.db") as base_url:
        yield base_url


@pytest.fixture
async def browser_context(crm: str) -> AsyncIterator[BrowserContext]:
    """A browser session logged in to `crm` (skips without Chromium)."""
    async with logged_in_browser(crm) as context:
        yield context


@pytest.fixture
def cli(capsys: pytest.CaptureFixture[str]) -> CliRunner:
    """Run `oncer ARGS` in a thread (it calls asyncio.run itself)."""

    async def run(*argv: str) -> CliResult:
        capsys.readouterr()
        code = await asyncio.to_thread(main, list(argv))
        out, err = capsys.readouterr()
        return CliResult(code, out, err)

    return run
