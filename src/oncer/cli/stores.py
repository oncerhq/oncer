"""Opening the ledger for a CLI command: never create one, never sweep it."""

import asyncio
import os
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from oncer.config import DEFAULT_STORE_URL, open_postgres_store, parse_sqlite_url
from oncer.store.base import LedgerStore
from oncer.store.sqlite import SqliteStore
from oncer.store.urls import is_postgres_url, mask_url


class CliError(Exception):
    """A problem to report to the person in one line, with exit code 1."""


@dataclass(frozen=True)
class OpenStore:
    """The opened store and a safe way to name it (no password)."""

    store: LedgerStore
    label: str


@asynccontextmanager
async def open_store(url: str | None) -> AsyncIterator[OpenStore]:
    """Open `url`, else ONCER_STORE, else ./oncer.db; close it at the end.

    A missing SQLite file is an error, not a new ledger: a typo in the path
    shouldn't look like an empty ledger. No recovery sweep runs, so reading
    changes nothing (`oncer recover` sweeps on purpose).
    """
    url = url or os.environ.get("ONCER_STORE") or DEFAULT_STORE_URL
    if is_postgres_url(url):
        store = await open_postgres_store(url)
        label = mask_url(url)
    else:
        try:
            path = parse_sqlite_url(url)
        except ValueError as error:
            raise CliError(str(error)) from None
        resolved = await asyncio.to_thread(path.resolve)
        if not await asyncio.to_thread(path.is_file):
            raise CliError(
                f"no ledger at {resolved}; pass --store or set ONCER_STORE to the"
                " ledger your agent uses"
            )
        try:
            store = await SqliteStore.open(path)
        except sqlite3.Error as error:
            raise CliError(f"can't open the ledger at {resolved}: {error}") from error
        label = str(resolved)
    try:
        yield OpenStore(store=store, label=label)
    finally:
        await store.close()
