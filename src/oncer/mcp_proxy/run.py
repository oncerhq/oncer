"""Starting the proxy: connect the upstream, guard the writes, serve over stdio."""

import os
import sqlite3
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import anyio
from mcp import Client
from mcp.client.session import LoggingFnT, MessageHandlerFnT
from mcp.server.lowlevel import Server
from mcp.server.models import InitializationOptions
from mcp.server.stdio import stdio_server
from mcp_types import PaginatedRequestParams, Tool

from oncer import config as oncer_config
from oncer.config import parse_sqlite_url
from oncer.core.models import Mode
from oncer.core.results import AgentMessages
from oncer.mcp_proxy.config import ConfigError, ProxyConfig, load_config
from oncer.mcp_proxy.server import Downstream, build_server
from oncer.mcp_proxy.upstream import UpstreamTarget, open_upstream, start_failure
from oncer.mcp_proxy.writes import GuardedWrite
from oncer.store.base import LedgerStore
from oncer.store.urls import is_postgres_url, mask_url

StoreOpener = Callable[[], Awaitable[LedgerStore]]


@dataclass(frozen=True)
class RunningProxy:
    """A proxy ready to serve: its server, how to start it, and its writes."""

    server: Server
    options: InitializationOptions
    writes: dict[str, GuardedWrite]


@asynccontextmanager
async def open_proxy(
    config: ProxyConfig,
    store: LedgerStore | StoreOpener,
    mode: Mode,
    *,
    upstream: UpstreamTarget | None = None,
    messages: AgentMessages | None = None,
) -> AsyncIterator[RunningProxy]:
    """Connect to the upstream and build the proxy server in front of it.

    Pass an opener as `store` to open the ledger only once the upstream checks out:
    a typo in the config then creates no ledger.
    """
    downstream = Downstream()
    target = upstream or config.upstream
    async with _connected(
        target,
        config,
        logging_callback=downstream.on_upstream_log,
        message_handler=downstream.on_upstream_message,
    ) as (client, tools):
        ledger = await store() if callable(store) else store
        writes = {
            write.tool: GuardedWrite(
                write,
                client,
                ledger,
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
    async with _connected(upstream or config.upstream, config) as (client, _tools):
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


@asynccontextmanager
async def _connected(
    target: UpstreamTarget,
    config: ProxyConfig,
    *,
    logging_callback: LoggingFnT | None = None,
    message_handler: MessageHandlerFnT | None = None,
) -> AsyncIterator[tuple[Client, dict[str, Tool]]]:
    """A checked upstream session. Startup problems are raised after the session
    closes, so they arrive as themselves, not inside a task group's ExceptionGroup."""
    problem: Exception | None = None
    async with AsyncExitStack() as stack:
        try:
            client = await stack.enter_async_context(
                open_upstream(
                    target,
                    logging_callback=logging_callback,
                    message_handler=message_handler,
                )
            )
            tools = await check_tools_exist(client, config)
        except ConfigError as error:
            problem = error
        except Exception as error:
            problem = start_failure(target, error)
        else:
            yield client, tools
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


def mode_line(mode: Mode, url: str) -> str:
    """The startup line saying whether anything will be blocked."""
    ledger = (
        mask_url(url) if is_postgres_url(url) else str(parse_sqlite_url(url).resolve())
    )
    if mode is Mode.SHADOW:
        return (
            "oncer mcp-proxy: SHADOW MODE: observing only, nothing is blocked"
            f" (ledger: {ledger})"
        )
    return f"oncer mcp-proxy: enforcing (ledger: {ledger})"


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
    url = store_url(store, config)
    oncer_config.configure(store=url)

    async def open_ledger() -> LedgerStore:
        try:
            return await oncer_config.current_store()
        except sqlite3.Error as error:
            path = parse_sqlite_url(url).resolve()
            raise ConfigError(f"can't open the ledger at {path}: {error}") from error

    try:
        async with open_proxy(config, open_ledger, mode) as proxy:
            # stdout belongs to the protocol; the person reads stderr.
            print(mode_line(mode, url), file=sys.stderr, flush=True)
            async with stdio_server() as (read, write):
                await proxy.server.run(read, write, proxy.options)
    finally:
        await oncer_config.close_current_store()
