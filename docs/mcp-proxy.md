# MCP proxy

`oncer mcp-proxy` puts Oncer in front of any MCP server, with no change to your
agent's code. It sits between the MCP client (Claude Code, Claude Desktop, the
OpenAI Agents SDK, any MCP client) and one upstream server. Everything passes
through untouched (tools, resources, prompts, notifications) except the tools you
mark as writes, which go through the ledger. The tool list, descriptions and
schemas stay exactly as the upstream sends them.

```bash
pip install 'oncer[mcp]'
oncer mcp-proxy --config oncer-mcp.toml             # add --shadow to only record
```

For Claude Code, without installing anything first:

```bash
claude mcp add crm -e CRM_TOKEN=your-token -- uvx --from "oncer[mcp]" oncer mcp-proxy --config /absolute/path/to/oncer-mcp.toml
```

For Claude Desktop, in `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "crm": {
      "command": "uvx",
      "args": ["--from", "oncer[mcp]", "oncer", "mcp-proxy",
               "--config", "/absolute/path/to/oncer-mcp.toml"],
      "env": { "CRM_TOKEN": "your-token" }
    }
  }
}
```

MCP clients start the proxy with a minimal environment, not your shell's, so
pass every secret the config reads (`${CRM_TOKEN}` in the config below) with
`-e` or the `env` block.

On startup the proxy prints one line on stderr saying which mode it's in:
`oncer mcp-proxy: enforcing (ledger: ...)`, or `oncer mcp-proxy: SHADOW MODE:
observing only, nothing is blocked (...)`.

## A config

```toml
--8<-- "snippets/oncer-mcp.toml"
```

The repository's `examples/mcp_proxy/` has a working config for the demo CRM's
MCP server.

## Reference

Top level:

| Setting | Default | Meaning |
|:---|:---|:---|
| `store` | `ONCER_STORE`, else `./oncer.db` | The ledger: a file path or `postgresql://` URL. `--store` overrides it. Created if missing. |
| `mode` | `"enforce"` | `"shadow"` forwards every call unchanged and only records. `--shadow` overrides it. |

`[upstream]`: either a command (stdio) or a URL (Streamable HTTP).

| Setting | Meaning |
|:---|:---|
| `command`, `args`, `env`, `cwd` | Run the server as a subprocess. |
| `url`, `headers` | Connect to a running server. |

`${NAME}` in `env` and `headers` values is read from the proxy's environment, so
secrets stay out of the file.

`[[write]]`, one per write tool:

| Setting | Default | Meaning |
|:---|:---|:---|
| `tool` | required | The upstream tool's name. |
| `key` | required | Argument names or dotted paths that identify the write; they alone form the action ID. |
| `type` | `mcp.<tool>` | The action type. Changing it changes the IDs. |
| `normalize` | none | Spellings of a key argument that count as the same: `lower`, `strip` (trim and collapse spaces), `casefold-strip` (both). The upstream still receives what the model sent. |
| `sensitive_fields` | none | Field names or dotted paths, redacted before anything is stored. |
| `external_ref` | none | Path to the new record's ID in the tool's result. |
| `timeout` | `60` | Seconds to wait for the upstream (also in shadow mode). |
| `visibility_delay` | `5` | Seconds after an unclear call before trusting a `not_found` probe. |
| `auto_retry_after_not_found` | `2` | Retries allowed after a probe confirms nothing was saved. |
| `lease_ttl`, `lease_wait` | `30`, `10` | As in the Python API. |
| `uncertain_errors` | `["timed out", "timeout", "connection reset", "503", "504"]` | Error-result text (whole words, any case) that means "unknown", not "failed". |
| `store_payload` | `false` | Keep the redacted arguments; needed by `shadow-report --probe`. |
| `store_result` | `false` | Keep the redacted result so a repeat can return it; by default only the reference is kept. |
| `inject_key` | none | For upstreams that accept idempotency keys: `{ argument = "idempotency_key", meta = true }` passes the action ID as that argument and/or in `_meta["io.oncer/action_id"]`. Never in shadow mode. |

`[write.probe]`, an upstream read tool that tells whether the write happened:

| Setting | Meaning |
|:---|:---|
| `tool` | The read tool, e.g. a search. |
| `arguments` | Probe argument = path into the write's arguments. |
| `fixed_arguments` | Probe arguments with fixed values. |
| `results` | Path to the list of records in the probe's result (empty: the result is one record). |
| `match` | Record field = path into the write's arguments; only matching records count. Use the same fields as `key`. |
| `external_ref` | Path to the ID inside the matching record. |

Matching records: none is `not_found`, one is `found`, more than one is
`ambiguous`. The visibility delay applies as in the Python API.

## What a write call does

In enforce mode:

- **New write:** the proxy records it, takes the lease, calls the upstream, and
  marks it `COMMITTED` on a clear result.
- **A repeat of a committed write:** the upstream isn't called. The reply says it
  was already done, with the action ID, when, and the reference if
  `external_ref` is set.
- **Timeout, lost connection, transport error, JSON-RPC internal error, or an
  error result matching `uncertain_errors`:** `UNKNOWN`, then the probe. Found:
  `COMMITTED`. Not found: nothing was saved, so it's retried (up to
  `auto_retry_after_not_found`), then `FAILED`. Ambiguous, or no
  probe: needs a person, and the reply names the `oncer resolve` command.
- **Running elsewhere:** the in-progress message.
- **Any other error result:** `FAILED`, passed through as sent. Invalid
  arguments and unknown tools are passed through too.

The proxy never tells the model to try again for anything that isn't `FAILED`.

## What the model sees

Every reply keeps the upstream's content and structured content, plus one plain
sentence saying whether the write happened, didn't, or can't be told yet. It
starts "Oncer (checking writes to &lt;server&gt;):", with the upstream server's
name, so the model doesn't take it for the server's words, and the server's own
error text is labelled as the server's. Anything that isn't `COMMITTED` is an error result.
`_meta["io.oncer/result"]` carries the status for programs.

Clients differ in what they pass to the model. Tested with Claude Code and the
OpenAI Agents SDK:

| Client | Result with structured content | Error result |
|:---|:---|:---|
| Claude Code | Only the structured content | The text |
| OpenAI Agents SDK | The text (only the structured content with `use_structured_content=True`) | The text |

Other clients may differ; the rules below are chosen so that either way the
model sees Oncer's sentence.

So Oncer puts its sentence where each client will show it:

- Replies that need a person, or say a write didn't happen or is unknown, are
  error results with no structured content: every client shows their text.
- **Output schemas.** If a write tool declares an output schema, clients reject a
  success without matching structured content. When the original result can't be
  shown (a repeat, or a write a probe confirmed), the proxy shows the record its
  probe finds, or the kept result with `store_result = true`, with Oncer's
  sentence added under an `oncer` key. The found record is never stored.
- If there's no record to show, or the schema has no room for the `oncer` key
  (`additionalProperties: false`), the reply is an error result whose text says
  the write did happen.

## Without a probe

Keys alone still stop repeats and races: a model that calls `create_contact`
again with the same email, in a later turn, is told it was already done. But an
unclear outcome can't be checked: the write stays `UNKNOWN` until a person runs
`oncer resolve`.
