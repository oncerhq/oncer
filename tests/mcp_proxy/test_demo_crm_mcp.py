"""The demo CRM's MCP server, behind the proxy."""

from pathlib import Path

import httpx
from mcp import Client
from mcp_proxy_support import ledger, oncer_line, status
from mcp_types import CallToolResult

from apps.demo_crm.mcp_server import build_server
from oncer.core.models import Mode
from oncer.mcp_proxy.config import ProxyConfig
from oncer.mcp_proxy.run import open_proxy
from oncer.store.base import LedgerStore

__all__ = ["ledger"]  # the fixture

CONFIG = ProxyConfig.model_validate(
    {
        "upstream": {"command": "in-process"},
        "write": [
            {
                "tool": "create_opportunity",
                "key": ["email"],
                "sensitive_fields": ["phone"],
                "external_ref": "id",
                "visibility_delay": 0.0,
                "probe": {
                    "tool": "search_opportunities",
                    "arguments": {"email": "email"},
                    "results": "results",
                    "match": {"email": "email"},
                    "external_ref": "id",
                },
            }
        ],
    }
)
ANA = {"name": "Ana", "email": "ana@example.com", "phone": "+55 11 99999-0000"}

DEMO_GUARD = "Oncer (the write guard between you and demo-crm):"


async def records(crm: str, email: str) -> int:
    async with httpx.AsyncClient(base_url=crm) as http:
        response = await http.get(
            "/api/opportunities", params={"email": email, "visibility_delay": "0"}
        )
    return len(response.json())


async def test_a_crm_timeout_after_saving_is_settled_by_the_search(
    crm: str, ledger: LedgerStore
) -> None:
    async with httpx.AsyncClient(base_url=crm) as admin:
        await admin.post("/_admin/faults", json={"slow_save": 2.0})
    upstream = build_server(crm, timeout=0.5)
    async with (
        open_proxy(CONFIG, ledger, Mode.ENFORCE, upstream=upstream) as proxy,
        Client(proxy.server, cache=None) as client,
    ):
        first = await client.call_tool("create_opportunity", ANA)
        async with httpx.AsyncClient(base_url=crm) as admin:
            await admin.post("/_admin/faults", json={})
        again = await client.call_tool("create_opportunity", ANA)
    assert isinstance(first, CallToolResult)
    assert status(first)["status"] == "COMMITTED"
    assert "a check of the system found it" in oncer_line(first)
    assert isinstance(again, CallToolResult)
    assert oncer_line(again).startswith(
        f"{DEMO_GUARD} this write was already done earlier"
    )
    assert await records(crm, "ana@example.com") == 1
    row = await ledger.get(str(status(first)["action_id"]))
    assert "99999" not in str(row.model_dump())


async def test_the_tools_are_plainly_named(crm: str, tmp_path: Path) -> None:
    async with Client(build_server(crm)) as client:
        tools = {tool.name for tool in (await client.list_tools()).tools}
        found = await client.call_tool("search_opportunities", {"email": "x@y.z"})
    assert tools == {"create_opportunity", "search_opportunities"}
    assert found.structured_content == {"results": []}
