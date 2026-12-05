"""Everything that isn't a configured write passes through untouched."""

from pathlib import Path

import anyio
import pytest
from mcp import Client
from mcp.server.lowlevel import Server
from mcp.shared.subscriptions import ToolsListChanged
from mcp_fake_upstream import FakeState, build_server
from mcp_proxy_support import CREATE, config, ledger, proxied
from mcp_types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
)

from oncer.core.models import ListFilter, Mode
from oncer.mcp_proxy.config import ConfigError
from oncer.mcp_proxy.run import open_proxy
from oncer.store.base import LedgerStore

__all__ = ["ledger"]  # the fixture


def without_meta(result: CallToolResult) -> dict[str, object]:
    return result.model_dump(exclude={"meta"})


async def test_the_tool_list_and_server_details_match_the_upstream(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, CREATE) as p:
        through = await p.client.list_tools()
        caps = p.client.server_capabilities
        info = p.client.server_info
        instructions = p.client.instructions
    async with Client(build_server(FakeState(tmp_path / "direct.db"))) as direct:
        expected = await direct.list_tools()
        assert caps.tools == direct.server_capabilities.tools
        assert caps.resources == direct.server_capabilities.resources
        assert caps.prompts == direct.server_capabilities.prompts
        assert caps.tools is not None and caps.tools.list_changed is True
        assert caps.completions is None
        assert info is not None and direct.server_info is not None
        assert info.name == direct.server_info.name == "fake-crm"
        assert instructions == direct.instructions
    assert [t.model_dump() for t in through.tools] == [
        t.model_dump() for t in expected.tools
    ]
    assert all(not t.name.startswith("oncer") for t in through.tools)


async def test_reads_and_their_errors_pass_through_unchanged(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, CREATE) as p:
        p.state.write("ana@example.com", "Ana", None)
        found = await p.client.call_tool("get_record", {"record_id": "r_1"})
        missing = await p.client.call_tool("get_record", {"record_id": "r_9"})
        searched = await p.client.call_tool(
            "search_records", {"email": "ana@example.com"}
        )
    async with Client(build_server(p.state)) as direct:
        assert without_meta(found) == without_meta(
            await direct.call_tool("get_record", {"record_id": "r_1"})
        )
        assert without_meta(missing) == without_meta(
            await direct.call_tool("get_record", {"record_id": "r_9"})
        )
    assert missing.is_error is True
    assert searched.structured_content == {
        "results": [{"id": "r_1", "email": "ana@example.com", "name": "Ana"}]
    }
    assert await ledger.list(ListFilter()) == []  # reads never touch the ledger


async def test_resources_and_prompts_pass_through(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, CREATE) as p:
        p.state.write("ana@example.com", "Ana", None)
        resources = await p.client.list_resources()
        read = await p.client.read_resource("records://all")
        prompts = await p.client.list_prompts()
        prompt = await p.client.get_prompt("summarise", {"record_id": "r_1"})
    assert [str(r.uri) for r in resources.resources] == ["records://all"]
    [contents] = read.contents
    assert '"email": "ana@example.com"' in contents.model_dump()["text"]
    assert [p.name for p in prompts.prompts] == ["summarise"]
    [message] = prompt.messages
    assert isinstance(message.content, TextContent)
    assert message.content.text == "Summarise record r_1 in one line."


async def test_progress_is_forwarded(tmp_path: Path, ledger: LedgerStore) -> None:
    seen: list[tuple[float, float | None, str | None]] = []

    async def record(progress: float, total: float | None, message: str | None) -> None:
        seen.append((progress, total, message))

    async with proxied(tmp_path, ledger, CREATE) as p:
        result = await p.client.call_tool(
            "count_to", {"n": 3}, progress_callback=record
        )
    assert isinstance(result, CallToolResult) and result.is_error is False
    assert seen == [
        (1.0, 3.0, "counted 1"),
        (2.0, 3.0, "counted 2"),
        (3.0, 3.0, "counted 3"),
    ]


async def test_only_what_the_upstream_offers_is_offered(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async def list_tools(
        ctx: object, params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        return ListToolsResult(
            tools=[Tool(name="ping", input_schema={"type": "object"})]
        )

    async def call_tool(ctx: object, params: CallToolRequestParams) -> CallToolResult:
        return CallToolResult(content=[TextContent(type="text", text="pong")])

    tools_only = Server("tools-only", on_list_tools=list_tools, on_call_tool=call_tool)
    async with (
        open_proxy(config(), ledger, Mode.ENFORCE, upstream=tools_only) as proxy,
        Client(proxy.server) as client,
    ):
        caps = client.server_capabilities
        assert (caps.resources, caps.prompts, caps.completions) == (None, None, None)
        pong = await client.call_tool("ping", {})
    assert pong.content == [TextContent(type="text", text="pong")]


async def test_a_write_tool_the_upstream_lacks_stops_the_proxy(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    misspelt = {**CREATE, "tool": "create_recrod"}
    with pytest.raises(ConfigError) as error:
        async with proxied(tmp_path, ledger, misspelt):
            pass
    assert str(error.value).startswith(
        "the upstream offers no tool named create_recrod (it offers: add_note,"
    )


async def test_an_upstream_tool_list_change_reaches_a_listening_client(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, CREATE) as p:
        async with p.client.listen(tools_list_changed=True) as events:
            await p.client.call_tool("announce_tools_changed", {})
            with anyio.fail_after(5):
                event = await anext(aiter(events))
    assert isinstance(event, ToolsListChanged)
