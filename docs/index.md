# Oncer

**Agents guess. Oncer checks.**

A timeout doesn't mean it failed. Your agent can't tell, so it charges
twice, books twice, or says "done" when nothing happened. Oncer finds
out what really happened before anything is retried.

Recorded before it runs · Checked against the real system · Unclear
cases go to a person

Works with any API or MCP server, and with browser agents.

![oncer demo: the same timed-out create, three ways](demo.gif)

```bash
pip install oncer
oncer demo
```

- [Quickstart](quickstart.md): install, wrap one function, see its timeline.
- [Why checking first isn't enough](check-then-retry.md): search lags behind
  saves, so "not found" doesn't mean it didn't happen.
- [Concepts](concepts.md): statuses, action keys, probes, leases and fencing.
- [MCP proxy](mcp-proxy.md): put Oncer in front of any MCP server, no code.
- [Shadow mode](shadow-mode.md): see what Oncer would catch before it changes
  anything.
- [Benchmark](benchmark.md): on timeouts, lost replies and crashes, naive
  retries created 101 duplicates; Oncer 0. Counting repeated calls and races
  too: 601 vs 0.
- [Limits and FAQ](limits-faq.md): what Oncer can't do.

Oncer is open source (Apache-2.0). The code is on
[GitHub](https://github.com/oncerhq/oncer).
