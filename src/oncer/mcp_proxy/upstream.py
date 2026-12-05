"""The upstream MCP server: connecting to it, and reading what its replies mean."""

import json
import re
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager

import httpx2
from mcp import Client, StdioServerParameters
from mcp.client import Transport
from mcp.client.session import LoggingFnT, MessageHandlerFnT
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.mcpserver import MCPServer
from mcp.shared.exceptions import MCPError
from mcp_types import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    CallToolResult,
    Implementation,
    InputRequiredResult,
    TextContent,
)

import oncer
from oncer.core.failures import DefinitiveFailure, ErrorClass
from oncer.mcp_proxy.config import UpstreamConfig
from oncer.store.urls import mask_url

# A Server runs the upstream in-process (tests); a config connects to a real one.
UpstreamTarget = UpstreamConfig | Server | MCPServer

# The upstream rejected the request itself, so the tool never ran.
_REJECTED_CODES = frozenset({INVALID_PARAMS, INVALID_REQUEST, METHOD_NOT_FOUND})
_CLIENT_INFO = Implementation(name="oncer-mcp-proxy", version=oncer.__version__)


class UpstreamToolError(DefinitiveFailure):
    """The tool answered with an error result: it didn't do the write."""

    def __init__(self, result: CallToolResult) -> None:
        super().__init__("the upstream tool returned an error result")
        self.result = result


class UncertainToolError(Exception):
    """The tool answered with an error that may hide a completed write."""

    def __init__(self, result: CallToolResult) -> None:
        super().__init__("the upstream tool returned an error that may follow a write")
        self.result = result


class NotAToolResultError(DefinitiveFailure):
    """The upstream asked for more input instead of acting; writes don't support it."""

    def __init__(self, reply: object) -> None:
        super().__init__(
            f"the upstream answered with {type(reply).__name__} instead of a result,"
            " which the proxy doesn't support for write tools; nothing was written"
        )
        self.reply = reply if isinstance(reply, InputRequiredResult) else None
        """Shadow mode passes an input request through as it came."""


class UpstreamStartError(Exception):
    """The upstream server couldn't be started or connected to."""


def describe_upstream(target: "UpstreamTarget") -> str:
    """How to name the upstream in an error: its command or URL, never headers."""
    if isinstance(target, UpstreamConfig):
        if target.command is not None:
            return " ".join([target.command, *target.args])
        return mask_url(target.url or "")
    return "the in-process server"


def start_failure(target: "UpstreamTarget", error: BaseException) -> UpstreamStartError:
    """One readable line for an upstream that wouldn't start."""
    while isinstance(error, BaseExceptionGroup) and len(error.exceptions) == 1:
        error = error.exceptions[0]
    # The SDK's and the OS's messages are about the connection, not the data.
    reason = (
        str(error)
        if isinstance(error, MCPError | OSError) and str(error)
        else type(error).__name__
    )
    failure = UpstreamStartError(
        f"couldn't start the upstream server ({describe_upstream(target)}): {reason}"
    )
    failure.__cause__ = error  # shown by --debug
    return failure


class ResultNotJsonError(ValueError):
    """A tool result with neither structured content nor one JSON text block."""


def classify_upstream_error(error: BaseException) -> ErrorClass | None:
    """Definitive only when the upstream says the tool never ran; else unknown."""
    if isinstance(error, MCPError) and error.code in _REJECTED_CODES:
        return "definitive"
    return None


def uncertain_pattern(phrases: Sequence[str]) -> re.Pattern[str] | None:
    """A case-insensitive pattern matching any phrase as whole words or numbers."""
    if not phrases:
        return None
    alternatives = "|".join(re.escape(phrase) for phrase in phrases)
    return re.compile(rf"(?<![A-Za-z0-9_])(?:{alternatives})(?![A-Za-z0-9_])", re.I)


def result_text(result: CallToolResult) -> str:
    """All the text blocks of a result, joined."""
    return "\n".join(b.text for b in result.content if isinstance(b, TextContent))


def result_json(result: CallToolResult) -> object:
    """The result as data: its structured content, else its one JSON text block."""
    if result.structured_content is not None:
        return result.structured_content
    texts = [b.text for b in result.content if isinstance(b, TextContent)]
    if len(texts) != 1:
        raise ResultNotJsonError("expected structured content or one text block")
    try:
        return json.loads(texts[0])
    except json.JSONDecodeError:
        raise ResultNotJsonError("the result's text isn't JSON") from None


@asynccontextmanager
async def open_upstream(
    target: UpstreamTarget,
    *,
    logging_callback: LoggingFnT | None = None,
    message_handler: MessageHandlerFnT | None = None,
) -> AsyncIterator[Client]:
    """A connected client for the upstream server, closed on exit."""
    async with AsyncExitStack() as stack:
        server = (
            await _transport(target, stack)
            if isinstance(target, UpstreamConfig)
            else target
        )
        client = Client(
            server,
            cache=None,  # pass-through: every request reaches the upstream
            client_info=_CLIENT_INFO,
            logging_callback=logging_callback,
            message_handler=message_handler,
        )
        yield await stack.enter_async_context(client)


async def _transport(
    config: UpstreamConfig, stack: AsyncExitStack
) -> StdioServerParameters | Transport:
    if config.command is not None:
        return StdioServerParameters(
            command=config.command, args=config.args, env=config.env, cwd=config.cwd
        )
    assert config.url is not None  # checked by UpstreamConfig
    http = await stack.enter_async_context(httpx2.AsyncClient(headers=config.headers))
    return streamable_http_client(config.url, http_client=http)
