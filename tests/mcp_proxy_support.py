"""Running the MCP proxy in tests: a real client, the proxy and the fake upstream,
all in-process, over a real ledger."""

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from cli_support import opened
from mcp import Client
from mcp_fake_upstream import FakeState, build_server
from mcp_types import CallToolResult, TextContent

from oncer.core.models import Mode
from oncer.mcp_proxy.config import ProxyConfig
from oncer.mcp_proxy.replies import RESULT_META
from oncer.mcp_proxy.run import RunningProxy, open_proxy
from oncer.store.base import LedgerStore

CREATE = {
    "tool": "create_record",
    "key": ["email"],
    "external_ref": "id",
    "timeout": 0.3,
    "visibility_delay": 0.0,
}
PROBE = {
    "tool": "search_records",
    "arguments": {"email": "email"},
    "results": "results",
    "match": {"email": "email"},
    "external_ref": "id",
}


@pytest.fixture
async def ledger(store_url: str) -> AsyncIterator[LedgerStore]:
    """A real-clock ledger on each backend (the proxy runs on real time)."""
    async with opened(store_url) as store:
        yield store


@dataclass(frozen=True)
class Proxied:
    """A client talking to the fake upstream through the proxy."""

    client: Client
    state: FakeState
    proxy: RunningProxy

    async def create(self, email: str, name: str = "Ana") -> CallToolResult:
        result = await self.client.call_tool(
            "create_record", {"email": email, "name": name}
        )
        assert isinstance(result, CallToolResult)
        return result


def config(*writes: Mapping[str, object]) -> ProxyConfig:
    """A proxy config with these [[write]] tables (the upstream is in-process)."""
    return ProxyConfig.model_validate(
        {"upstream": {"command": "in-process"}, "write": list(writes)}
    )


@asynccontextmanager
async def proxied(
    tmp_path: Path,
    store: LedgerStore,
    *writes: Mapping[str, object],
    mode: Mode = Mode.ENFORCE,
) -> AsyncIterator[Proxied]:
    """The fake upstream behind the proxy, and a client in front of it."""
    state = FakeState(tmp_path / "crm.db")
    async with (
        open_proxy(config(*writes), store, mode, upstream=build_server(state)) as proxy,
        Client(proxy.server, cache=None) as client,
    ):
        yield Proxied(client, state, proxy)


def texts(result: CallToolResult) -> list[str]:
    """The text blocks of a reply."""
    return [block.text for block in result.content if isinstance(block, TextContent)]


GUARD = "Oncer (the write guard between you and fake-crm):"
"""How the proxy's own sentences start, in front of the fake upstream."""


def oncer_line(result: CallToolResult) -> str:
    """The proxy's own sentence: the last text block."""
    return texts(result)[-1]


def status(result: CallToolResult) -> dict[str, object]:
    """The structured status the proxy adds to `_meta`."""
    assert result.meta is not None
    value = result.meta[RESULT_META]
    assert isinstance(value, dict)
    return value
