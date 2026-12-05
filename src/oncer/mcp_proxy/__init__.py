"""The local MCP proxy (`oncer mcp-proxy`, extra `oncer[mcp]`).

Sits between an MCP client and one upstream MCP server and passes everything
through, except the configured write tools, which go through the ledger.
"""
