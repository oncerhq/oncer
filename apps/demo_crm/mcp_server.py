"""The demo CRM as an MCP server, for trying the proxy against a real "legacy" system.

    uv run --extra mcp python -m apps.demo_crm.mcp_server

It serves over stdio. DEMO_CRM_URL is the CRM; DEMO_CRM_TIMEOUT its timeout (seconds).

Like many real MCP servers, it turns every failure into an error result, and says
nothing about whether a timed-out create was saved.
"""

import logging
import os

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel

from apps.demo_crm.client import (
    NewOpportunity,
    Opportunity,
    create_opportunity,
    search_opportunities,
)

DEFAULT_CRM_URL = "http://127.0.0.1:8100"
CRM_TIMEOUT_SECONDS = 5.0


class SearchResult(BaseModel):
    """What a search found."""

    results: list[Opportunity]


def build_server(crm_url: str, timeout: float = CRM_TIMEOUT_SECONDS) -> MCPServer:
    """The MCP server, talking to the demo CRM at `crm_url`."""
    server = MCPServer(
        "demo-crm", instructions="The demo CRM: create and find sales opportunities."
    )

    def crm() -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=crm_url, timeout=timeout)

    # Named explicitly: the functions' own names would shadow the client's.
    @server.tool(
        name="create_opportunity",
        description="Create a sales opportunity. Not idempotent: calling it twice"
        " creates two.",
    )
    async def create_opportunity_tool(
        name: str, email: str, phone: str = "", notes: str = ""
    ) -> Opportunity:
        opportunity = NewOpportunity(name=name, email=email, phone=phone, notes=notes)
        try:
            async with crm() as http:
                saved = await create_opportunity(http, opportunity)
        except httpx.TimeoutException:
            raise ToolError("request timed out") from None
        except httpx.HTTPStatusError as error:
            raise ToolError(f"the CRM answered {error.response.status_code}") from None
        return Opportunity(id=saved, name=name, email=email)

    @server.tool(
        name="search_opportunities", description="Find opportunities by email."
    )
    async def search_opportunities_tool(email: str) -> SearchResult:
        async with crm() as http:
            return SearchResult(results=await search_opportunities(http, email))

    return server


def main() -> None:
    """Serve over stdio."""
    # httpx logs every request URL at INFO, and search URLs carry the email.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    url = os.environ.get("DEMO_CRM_URL", DEFAULT_CRM_URL)
    timeout = float(os.environ.get("DEMO_CRM_TIMEOUT", CRM_TIMEOUT_SECONDS))
    build_server(url, timeout).run("stdio")


if __name__ == "__main__":  # pragma: no cover
    main()
