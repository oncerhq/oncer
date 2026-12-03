"""Fresh, isolated Postgres schemas for tests (when ONCER_TEST_POSTGRES_URL is set)."""

import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import quote, urlsplit, urlunsplit

import pytest

POSTGRES_URL = os.environ.get("ONCER_TEST_POSTGRES_URL", "")

requires_postgres = pytest.mark.skipif(
    not POSTGRES_URL, reason="set ONCER_TEST_POSTGRES_URL to run against Postgres"
)


def with_search_path(url: str, schema: str) -> str:
    """`url` with every connection's tables looked up (and created) in `schema`."""
    parts = urlsplit(url)
    option = "options=" + quote(f"-csearch_path={schema}", safe="")
    query = f"{parts.query}&{option}" if parts.query else option
    return urlunsplit(parts._replace(query=query))


@asynccontextmanager
async def fresh_schema() -> AsyncIterator[str]:
    """Yield a store URL for a new empty schema; drop the schema afterwards."""
    import psycopg
    from psycopg import sql

    schema = f"oncer_test_{secrets.token_hex(6)}"
    name = sql.Identifier(schema)
    async with await psycopg.AsyncConnection.connect(
        POSTGRES_URL, autocommit=True
    ) as connection:
        await connection.execute(sql.SQL("CREATE SCHEMA {}").format(name))
        try:
            yield with_search_path(POSTGRES_URL, schema)
        finally:
            await connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(name))
