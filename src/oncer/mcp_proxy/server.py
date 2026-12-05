"""The MCP server the client talks to: the upstream's own surface, with writes guarded.

Only capabilities the upstream offers are offered, and everything but the
configured write tools is forwarded untouched.
"""

import logging
from typing import Any, cast

from mcp import Client
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.lowlevel.server import NotificationOptions
from mcp.server.models import InitializationOptions
from mcp.server.session import ServerSession
from mcp.server.subscriptions import InMemorySubscriptionBus, ListenHandler
from mcp.shared.dispatcher import ProgressFnT
from mcp.shared.exceptions import MCPError
from mcp.shared.subscriptions import (
    PromptsListChanged,
    ResourcesListChanged,
    ResourceUpdated,
    ServerEvent,
    ToolsListChanged,
)
from mcp_types import (
    INTERNAL_ERROR,
    CallToolRequestParams,
    CallToolResult,
    CompleteRequestParams,
    CompleteResult,
    EmptyResult,
    GetPromptRequestParams,
    GetPromptResult,
    InputRequiredResult,
    ListPromptsResult,
    ListResourcesResult,
    ListResourceTemplatesResult,
    ListToolsResult,
    LoggingMessageNotificationParams,
    PaginatedRequestParams,
    PromptListChangedNotification,
    ReadResourceRequestParams,
    ReadResourceResult,
    RequestParamsMeta,
    ResourceListChangedNotification,
    ResourceUpdatedNotification,
    ServerCapabilities,
    SubscribeRequestParams,
    ToolListChangedNotification,
    UnsubscribeRequestParams,
)
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from oncer.mcp_proxy.writes import CallExtras, GuardedWrite, forwarded_meta

logger = logging.getLogger("oncer.mcp_proxy")

# Any: the proxy keeps no lifespan state, and the SDK's context is generic over it.
Context = ServerRequestContext[Any]


class Downstream:
    """Where the upstream's change notifications go: a bus that modern clients
    read through `subscriptions/listen`, and the session of a legacy client."""

    def __init__(self) -> None:
        self.bus = InMemorySubscriptionBus()
        self._legacy: ServerSession | None = None

    def remember(self, ctx: Context) -> None:
        # Classic notifications exist only before 2026-07-28; later clients listen.
        if ctx.protocol_version not in MODERN_PROTOCOL_VERSIONS:
            self._legacy = ctx.session

    async def publish(self, event: ServerEvent) -> None:
        """Pass one upstream change on to whoever is listening."""
        await self.bus.publish(event)
        session = self._legacy
        if session is None:
            return
        if isinstance(event, ToolsListChanged):
            await session.send_tool_list_changed()
        elif isinstance(event, ResourcesListChanged):
            await session.send_resource_list_changed()
        elif isinstance(event, PromptsListChanged):
            await session.send_prompt_list_changed()
        else:
            await session.send_resource_updated(event.uri)

    async def on_upstream_message(self, message: object) -> None:
        """A legacy upstream's notification, as an event."""
        if isinstance(message, Exception):
            logger.warning("oncer-mcp-proxy: upstream: %s", type(message).__name__)
            return
        event = _EVENTS.get(type(message))
        if event is not None:
            await self.publish(event)
        elif isinstance(message, ResourceUpdatedNotification):
            await self.publish(ResourceUpdated(uri=str(message.params.uri)))

    async def on_upstream_log(self, params: LoggingMessageNotificationParams) -> None:
        if self._legacy is not None:
            await self._legacy.send_log_message(
                params.level, params.data, logger=params.logger
            )

    async def relay(self, upstream: Client) -> None:
        """A modern upstream's change events, until the session ends."""
        caps = upstream.server_capabilities
        tools = bool(caps.tools and caps.tools.list_changed)
        prompts = bool(caps.prompts and caps.prompts.list_changed)
        resources = bool(caps.resources and caps.resources.list_changed)
        if upstream.protocol_version not in MODERN_PROTOCOL_VERSIONS:
            return
        if not (tools or prompts or resources):
            return
        try:
            async with upstream.listen(
                tools_list_changed=tools,
                prompts_list_changed=prompts,
                resources_list_changed=resources,
            ) as events:
                async for event in events:
                    await self.publish(event)
        except Exception as error:
            # Changes stop being relayed; tools and writes keep working.
            logger.warning(
                "oncer-mcp-proxy: stopped relaying upstream changes (%s)",
                type(error).__name__,
            )


_EVENTS: dict[type, ServerEvent] = {
    ToolListChangedNotification: ToolsListChanged(),
    PromptListChangedNotification: PromptsListChanged(),
    ResourceListChangedNotification: ResourcesListChanged(),
}


def build_server(
    upstream: Client, writes: dict[str, GuardedWrite], downstream: Downstream
) -> tuple[Server, InitializationOptions]:
    """A server mirroring the upstream, and the options to run it with."""
    caps = upstream.server_capabilities
    info = upstream.server_info
    forward = _Forward(upstream, writes, downstream)
    tools, resources, prompts = caps.tools, caps.resources, caps.prompts
    subscribe = resources is not None and bool(resources.subscribe)
    server: Server = Server(
        info.name if info is not None else "oncer-mcp-proxy",
        version=info.version if info is not None else "",
        title=info.title if info is not None else None,
        instructions=upstream.instructions,
        on_list_tools=forward.list_tools if tools else None,
        on_call_tool=forward.call if tools else None,
        on_list_resources=forward.list_resources if resources else None,
        on_list_resource_templates=(
            forward.list_resource_templates if resources else None
        ),
        on_read_resource=forward.read_resource if resources else None,
        on_subscribe_resource=forward.subscribe if subscribe else None,
        on_unsubscribe_resource=forward.unsubscribe if subscribe else None,
        on_list_prompts=forward.list_prompts if prompts else None,
        on_get_prompt=forward.get_prompt if prompts else None,
        on_completion=forward.complete if caps.completions is not None else None,
        on_subscriptions_listen=(
            ListenHandler(downstream.bus) if _announces_changes(caps) else None
        ),
    )
    changes = NotificationOptions(
        tools_changed=bool(caps.tools and caps.tools.list_changed),
        resources_changed=bool(caps.resources and caps.resources.list_changed),
        prompts_changed=bool(caps.prompts and caps.prompts.list_changed),
    )
    return server, server.create_initialization_options(changes)


def _announces_changes(caps: ServerCapabilities) -> bool:
    return bool(
        (caps.tools and caps.tools.list_changed)
        or (caps.prompts and caps.prompts.list_changed)
        or (
            caps.resources and (caps.resources.list_changed or caps.resources.subscribe)
        )
    )


class _Forward:
    """The request handlers: write tools through the ledger, the rest forwarded."""

    def __init__(
        self, upstream: Client, writes: dict[str, GuardedWrite], downstream: Downstream
    ) -> None:
        self._upstream = upstream
        self._writes = writes
        self._downstream = downstream

    async def list_tools(
        self, ctx: Context, params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        self._downstream.remember(ctx)
        return await self._upstream.session.list_tools(params=params)

    async def call(
        self, ctx: Context, params: CallToolRequestParams
    ) -> CallToolResult | InputRequiredResult:
        self._downstream.remember(ctx)
        progress = _progress_forwarder(ctx)
        write = self._writes.get(params.name)
        if write is not None:
            extras = CallExtras(meta=forwarded_meta(ctx.meta), progress=progress)
            return await write.call(dict(params.arguments or {}), extras)
        result = await self._upstream.session.call_tool(
            params.name,
            params.arguments,
            progress_callback=progress,
            meta=_meta(ctx),
            input_responses=params.input_responses,
            request_state=params.request_state,
            allow_input_required=True,
        )
        if not isinstance(result, CallToolResult | InputRequiredResult):
            raise MCPError(INTERNAL_ERROR, "the upstream sent an unsupported result")
        return result

    async def list_resources(
        self, ctx: Context, params: PaginatedRequestParams | None
    ) -> ListResourcesResult:
        self._downstream.remember(ctx)
        return await self._upstream.session.list_resources(params=params)

    async def list_resource_templates(
        self, ctx: Context, params: PaginatedRequestParams | None
    ) -> ListResourceTemplatesResult:
        self._downstream.remember(ctx)
        return await self._upstream.session.list_resource_templates(params=params)

    async def read_resource(
        self, ctx: Context, params: ReadResourceRequestParams
    ) -> ReadResourceResult | InputRequiredResult:
        self._downstream.remember(ctx)
        return await self._upstream.session.read_resource(
            str(params.uri),
            input_responses=params.input_responses,
            request_state=params.request_state,
            meta=_meta(ctx),
            allow_input_required=True,
        )

    async def subscribe(
        self, ctx: Context, params: SubscribeRequestParams
    ) -> EmptyResult:
        self._downstream.remember(ctx)
        return await self._upstream.session.subscribe_resource(str(params.uri))

    async def unsubscribe(
        self, ctx: Context, params: UnsubscribeRequestParams
    ) -> EmptyResult:
        self._downstream.remember(ctx)
        return await self._upstream.session.unsubscribe_resource(str(params.uri))

    async def list_prompts(
        self, ctx: Context, params: PaginatedRequestParams | None
    ) -> ListPromptsResult:
        self._downstream.remember(ctx)
        return await self._upstream.session.list_prompts(params=params)

    async def get_prompt(
        self, ctx: Context, params: GetPromptRequestParams
    ) -> GetPromptResult | InputRequiredResult:
        self._downstream.remember(ctx)
        return await self._upstream.session.get_prompt(
            params.name,
            params.arguments,
            input_responses=params.input_responses,
            request_state=params.request_state,
            meta=_meta(ctx),
            allow_input_required=True,
        )

    async def complete(
        self, ctx: Context, params: CompleteRequestParams
    ) -> CompleteResult:
        self._downstream.remember(ctx)
        context = params.context.arguments if params.context is not None else None
        return await self._upstream.session.complete(
            params.ref,
            {"name": params.argument.name, "value": params.argument.value},
            context_arguments=context,
        )


def _meta(ctx: Context) -> RequestParamsMeta | None:
    meta = forwarded_meta(ctx.meta)
    return cast(RequestParamsMeta, meta) if meta else None


def _progress_forwarder(ctx: Context) -> ProgressFnT:
    # report_progress is a no-op when the client didn't ask for progress.
    session = ctx.session

    async def forward(
        progress: float, total: float | None, message: str | None
    ) -> None:
        await session.report_progress(progress, total, message)

    return forward
