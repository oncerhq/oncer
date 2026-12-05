"""Starting the proxy: connect the upstream, guard the writes, serve over stdio."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import anyio
from mcp import Client
from mcp.server.lowlevel import Server
from mcp.server.models import InitializationOptions
from mcp.server.stdio import stdio_server
from mcp_types import PaginatedRequestParams, Tool

from oncer import config as oncer_config
from oncer.core.models import Mode
from oncer.core.results import AgentMessages
from oncer.mcp_proxy.config import ConfigError, ProxyConfig, load_config
from oncer.mcp_proxy.server import Downstream, build_server
from oncer.mcp_proxy.upstream import UpstreamTarget, open_upstream
from oncer.mcp_proxy.writes import GuardedWrite
from oncer.store.base import LedgerStore


@dataclass(frozen=True)
class RunningProxy:
    """A proxy ready to serve: its server, how to start it, and its writes."""

    server: Server
    options: InitializationOptions
    writes: dict[str, GuardedWrite]


@asynccontextmanager
async def open_proxy(
    config: ProxyConfig,
    store: LedgerStore,
    mode: Mode,
    *,
    upstream: UpstreamTarget | None = None,
    messages: AgentMessages | None = None,
) -> AsyncIterator[RunningProxy]:
    """Connect to the upstream and build the proxy server in front of it."""
    downstream = Downstream()
    problem: ConfigError | None = None
    async with open_upstream(
        upstream or config.upstream,
        logging_callback=downstream.on_upstream_log,
        message_handler=downstream.on_upstream_message,
    ) as client:
        try:
            tools = await check_tools_exist(client, config)
        except ConfigError as error:
            # Raised after the session closes, so it isn't wrapped in a task group.
            problem = error
        else:
            writes = {
                write.tool: GuardedWrite(
                    write,
                    client,
                    store,
                    mode,
                    messages or AgentMessages(),
                    output_schema=tools[write.tool].output_schema,
                )
                for write in config.write
            }
            server, options = build_server(client, writes, downstream)
            async with anyio.create_task_group() as relaying:
                relaying.start_soon(downstream.relay, client)
                try:
                    yield RunningProxy(server, options, writes)
                finally:
                    relaying.cancel_scope.cancel()
                    _close(writes)
    if problem is not None:
        raise problem


@asynccontextmanager
async def open_probes(
    config: ProxyConfig,
    store: LedgerStore,
    *,
    upstream: UpstreamTarget | None = None,
) -> AsyncIterator[dict[str, GuardedWrite]]:
    """The write tools with their probes, over a session that never writes.

    For `oncer shadow-report --mcp-config`: declaring them lets the report find
    each action's probe; hold the returned dict while the report runs.
    """
    problem: ConfigError | None = None
    async with open_upstream(upstream or config.upstream) as client:
        try:
            await check_tools_exist(client, config)
        except ConfigError as error:
            problem = error
        else:
            writes = {
                write.tool: GuardedWrite(
                    write,
                    client,
                    store,
                    Mode.SHADOW,
                    AgentMessages(),
                    writes_allowed=False,
                )
                for write in config.write
            }
            try:
                yield writes
            finally:
                _close(writes)
    if problem is not None:
        raise problem


async def check_tools_exist(client: Client, config: ProxyConfig) -> dict[str, Tool]:
    """The upstream's tools by name. Fails if a write or probe tool isn't offered:
    a misspelt name would let its writes through unguarded."""
    tools = {tool.name: tool for tool in await _tools(client)}
    offered = set(tools)
    wanted = [w.tool for w in config.write]
    wanted += [w.probe.tool for w in config.write if w.probe is not None]
    missing = sorted({name for name in wanted if name not in offered})
    if missing:
        raise ConfigError(
            f"the upstream offers no tool named {', '.join(missing)}"
            f" (it offers: {', '.join(sorted(offered)) or 'no tools'})"
        )
    return tools


async def _tools(client: Client) -> list[Tool]:
    if client.server_capabilities.tools is None:
        return []
    tools: list[Tool] = []
    cursor: str | None = None
    while True:
        params = None if cursor is None else PaginatedRequestParams(cursor=cursor)
        page = await client.session.list_tools(params=params)
        tools += page.tools
        cursor = page.next_cursor
        if cursor is None:
            return tools


def _close(writes: dict[str, GuardedWrite]) -> None:
    for write in writes.values():
        write.close()


def store_url(cli_store: str | None, config: ProxyConfig) -> str:
    """--store, else the config's store, else ONCER_STORE, else ./oncer.db."""
    return (
        cli_store
        or config.store
        or os.environ.get("ONCER_STORE")
        or oncer_config.DEFAULT_STORE_URL
    )


async def serve(config_path: Path, *, store: str | None, shadow: bool) -> None:
    """Run the proxy over stdio until the client disconnects."""
    config = load_config(config_path)
    mode = Mode.SHADOW if shadow or config.mode == "shadow" else Mode.ENFORCE
    oncer_config.configure(store=store_url(store, config))
    try:
        ledger = await oncer_config.current_store()
        async with (
            open_proxy(config, ledger, mode) as proxy,
            stdio_server() as (read, write),
        ):
            await proxy.server.run(read, write, proxy.options)
    finally:
        await oncer_config.close_current_store()
