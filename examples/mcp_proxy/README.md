# MCP proxy examples

`oncer-mcp.toml` puts the demo CRM's MCP server behind the proxy, enforcing. The demo
CRM is part of this repository, not the `oncer` package, so run these from a checkout
of the repository root:

```bash
uv run python -m apps.demo_crm                    # the CRM (http://127.0.0.1:8100)
uv run --extra mcp oncer mcp-proxy --config examples/mcp_proxy/oncer-mcp.toml
```

To use it from Claude Code (replace the path with your checkout):

```bash
claude mcp add crm -- uv --directory /absolute/path/to/oncer run --extra mcp oncer mcp-proxy --config examples/mcp_proxy/oncer-mcp.toml
```

`claude_desktop_config.json` does the same for Claude Desktop.

For your own MCP server you don't need the repository: install `oncer[mcp]` (or use
`uvx --from 'oncer[mcp]' oncer mcp-proxy ...`) and point `[upstream]` at your server.
