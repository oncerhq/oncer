"""A Streamable HTTP upstream: same guarantees, headers passed through."""

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import uvicorn
from mcp import Client
from mcp_fake_upstream import FakeState, build_server
from mcp_proxy_support import GUARD, ledger, oncer_line, status, texts
from mcp_types import CallToolResult

from oncer.core.models import Mode
from oncer.mcp_proxy.config import load_config
from oncer.mcp_proxy.run import open_proxy
from oncer.store.base import LedgerStore

__all__ = ["ledger"]  # the fixture

pytestmark = pytest.mark.slow


@contextmanager
def serving_over_http(state: FakeState) -> Iterator[str]:
    """The fake upstream on a free local port; yields its MCP endpoint URL."""
    config = uvicorn.Config(
        build_server(state).streamable_http_app(),
        host="127.0.0.1",
        port=0,
        log_level="warning",
        timeout_graceful_shutdown=1,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("the fake upstream did not start")
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


async def test_writes_are_guarded_and_headers_reach_the_upstream(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    state = FakeState(tmp_path / "crm.db")
    path = tmp_path / "oncer-mcp.toml"
    with serving_over_http(state) as url:
        path.write_text(
            f'[upstream]\nurl = "{url}"\n'
            'headers = { X-Team = "sales-${TEAM}" }\n'
            '[[write]]\ntool = "create_record"\nkey = ["email"]\n'
            # Generous: this test is about HTTP, not timeouts; CI can be slow.
            'external_ref = "id"\ntimeout = 10\n'
        )
        config = load_config(path, {"TEAM": "eu"})
        async with (
            open_proxy(config, ledger, Mode.ENFORCE) as proxy,
            Client(proxy.server, cache=None) as client,
        ):
            arguments = {"email": "ana@example.com", "name": "Ana"}
            first = await client.call_tool("create_record", arguments)
            again = await client.call_tool("create_record", arguments)
            header = await client.call_tool("echo_header", {"name": "X-Team"})
    assert isinstance(first, CallToolResult) and isinstance(again, CallToolResult)
    assert status(first)["status"] == "COMMITTED"
    assert oncer_line(again).startswith(f"{GUARD} this write was already done earlier")
    assert len(state.records()) == 1
    assert texts(header) == ["sales-eu"]
