"""The real chain: an MCP client, the `oncer mcp-proxy` process, the demo CRM's MCP
server process, and the demo CRM, whose create saves and then never answers."""

import json
import sys
from pathlib import Path

import httpx
import pytest
from cli_support import opened
from mcp import Client, StdioServerParameters
from mcp_proxy_support import texts
from mcp_types import CallToolResult

from oncer.core.status import Status

pytestmark = pytest.mark.slow

REPO = Path(__file__).resolve().parents[2]
ANA = {"name": "Website redesign", "email": "ana@example.com"}
PROBE = """
[write.probe]
tool = "search_opportunities"
arguments = { email = "email" }
results = "results"
match = { email = "email", name = "name" }
external_ref = "id"
"""

DEMO_GUARD = "Oncer (the write guard between you and demo-crm):"


def write_config(tmp_path: Path, crm: str, store_url: str, *, probe: bool) -> Path:
    path = tmp_path / "oncer-mcp.toml"
    path.write_text(
        f"""
store = {json.dumps(store_url)}

[upstream]
command = {json.dumps(sys.executable)}
args = ["-m", "apps.demo_crm.mcp_server"]
cwd = {json.dumps(str(REPO))}
env = {{ DEMO_CRM_URL = {json.dumps(crm)}, DEMO_CRM_TIMEOUT = "1" }}

[[write]]
tool = "create_opportunity"
key = ["email", "name"]
external_ref = "id"
visibility_delay = 0.2
"""
        + (PROBE if probe else "")
    )
    return path


async def create_with_lost_response(crm: str, config: Path) -> CallToolResult:
    async with httpx.AsyncClient(base_url=crm) as admin:
        await admin.post("/_admin/faults", json={"drop_response": True})
    proxy = StdioServerParameters(
        command=sys.executable,
        args=["-m", "oncer.cli", "mcp-proxy", "--config", str(config)],
        cwd=str(REPO),
    )
    async with Client(proxy, cache=None) as client:
        result = await client.call_tool("create_opportunity", ANA)
    assert isinstance(result, CallToolResult)
    return result


async def saved(crm: str) -> int:
    async with httpx.AsyncClient(base_url=crm) as http:
        found = await http.get("/api/opportunities", params={"email": ANA["email"]})
    return len(found.json())


async def test_with_a_probe_the_model_is_told_the_write_happened(
    tmp_path: Path, crm: str, store_url: str
) -> None:
    config = write_config(tmp_path, crm, store_url, probe=True)
    result = await create_with_lost_response(crm, config)

    action = result.meta["io.oncer/result"]["action_id"]  # type: ignore[index]
    record = {"id": 1, "name": "Website redesign", "email": "ana@example.com"}
    assert result.is_error is False
    line = (
        f"{DEMO_GUARD} this write happened: a check of the system found it, so it"
        f" was not sent again (action {action}, record 1). The result shown is the"
        " record that check found, not the reply to the original call. The action"
        " completed. You may confirm it to the user."
    )
    # Claude Code shows the model only the structured content: the note is in it.
    noted = {**record, "oncer": line}
    assert result.structured_content == noted
    assert texts(result) == [json.dumps(noted, indent=2), line]
    async with opened(store_url) as ledger:
        row = await ledger.get(action)
    assert (row.status, row.external_ref) == (Status.COMMITTED, "1")
    assert await saved(crm) == 1


async def test_without_a_probe_the_model_is_told_a_person_must_check(
    tmp_path: Path, crm: str, store_url: str
) -> None:
    config = write_config(tmp_path, crm, store_url, probe=False)
    result = await create_with_lost_response(crm, config)

    action = result.meta["io.oncer/result"]["action_id"]  # type: ignore[index]
    assert result.is_error is True
    assert result.structured_content is None
    assert texts(result) == [
        "Reply from demo-crm (not from Oncer): Error executing tool"
        " create_opportunity: request timed out",
        f"{DEMO_GUARD} it is not known whether this write happened (action {action})."
        " Do not call this tool again. The result could not be confirmed"
        " automatically and needs a person to check it. Tell the user it is"
        " unconfirmed. A person can check the system and settle it with: oncer"
        f" resolve {action} --committed (or --failed) --by NAME",
    ]
    async with opened(store_url) as ledger:
        row = await ledger.get(action)
    assert row.status is Status.UNKNOWN
    assert await saved(crm) == 1
