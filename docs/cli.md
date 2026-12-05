# CLI reference

Every command reads the ledger from `--store`, else `ONCER_STORE`, else
`./oncer.db`. A store is a file path, a `sqlite:///` URL or a `postgresql://` URL.
The read commands never create a ledger. Errors are one line; add `--debug` for
the traceback. `--json` prints machine-readable output for `list`, `timeline` and
`shadow-report`.

## oncer list

```bash
oncer list                              # newest first
oncer list --status UNKNOWN             # what needs attention
oncer list --type crm.create_contact --since 24h --limit 100
```

`--since` takes `30m`, `12h`, `7d`, `2w` or a date. An `UNKNOWN` that needs a
person shows as `UNKNOWN (needs a person)`.

## oncer timeline

```bash
oncer timeline <action_id>              # one action, event by event
oncer timeline last                     # the newest action
oncer timeline last --demo              # the last `oncer demo` run
```

## oncer resolve

After checking the real system, settle an `UNKNOWN` action:

```bash
oncer resolve <action_id> --committed --by jay --ref c_123 --note "saw it in the CRM"
oncer resolve <action_id> --failed --by jay   # the next run may try again
```

`--by` and `--note` are kept as evidence; `--ref` records which record it was.

## oncer recover

```bash
oncer recover
```

Moves actions left `IN_FLIGHT` by a dead worker (its lease expired) to
`UNKNOWN`, so their next run probes instead of repeating. Every process also does
this when it first opens the ledger.

## oncer shadow-report

```bash
oncer shadow-report --since 7d
oncer shadow-report --probe --import yourapp.tools
oncer shadow-report --probe --mcp-config oncer-mcp.toml --apply
```

What shadow mode would have caught. `--probe` runs each flagged action's probe to
see what actually happened; `--apply` also moves `UNKNOWN` actions as enforce
mode would. See [Shadow mode](shadow-mode.md).

## oncer mcp-proxy

```bash
oncer mcp-proxy --config oncer-mcp.toml
oncer mcp-proxy --config oncer-mcp.toml --store postgresql://host/db --shadow
```

Needs `oncer[mcp]`. Unlike the read commands, it creates the ledger if it's missing. See [MCP proxy](mcp-proxy.md).

## oncer demo

```bash
oncer demo --naive
oncer demo --check-then-retry
oncer demo
```

A few seconds each, offline. The Oncer run keeps its ledger in a temporary folder
until the next run, for `oncer timeline last --demo`.

## oncer bench

```bash
oncer bench [--runs N] [--seed N] [--fault-rate F] [--browser]
```

Runs the published [benchmark](benchmark.md) from a checkout of the repository;
elsewhere it prints the clone command.
