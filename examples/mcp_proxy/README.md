# MCP proxy examples

- `oncer-mcp.toml`: the demo CRM's MCP server behind the proxy, in shadow mode.
- `claude_desktop_config.json`: add the proxy to Claude Desktop. Use an absolute
  path to your config.

For Claude Code:

```bash
claude mcp add crm -- uvx --from "oncer[mcp]" oncer mcp-proxy --config /absolute/path/to/oncer-mcp.toml
```
