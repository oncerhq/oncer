"""Running the `oncer` CLI in tests, and seeding a ledger for it."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from oncer import config
from oncer.store.base import LedgerStore
from oncer.store.sqlite import SqliteStore


@dataclass(frozen=True)
class CliResult:
    """What one `oncer ...` run printed and returned."""

    code: int
    out: str
    err: str


CliRunner = Callable[..., Awaitable[CliResult]]


@asynccontextmanager
async def opened(url: str) -> AsyncIterator[LedgerStore]:
    """The store at `url`, for seeding a ledger before running the CLI."""
    if url.startswith("sqlite:///"):
        async with await SqliteStore.open(config.parse_sqlite_url(url)) as sqlite:
            yield sqlite
        return
    postgres = await config.open_postgres_store(url)
    try:
        yield postgres
    finally:
        await postgres.close()
