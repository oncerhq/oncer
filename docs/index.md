# Oncer

**Oncer stops AI agents from repeating writes when a call times out, for systems
without idempotency keys: portals, ERPs, EHRs, CRMs and web forms.**

A timeout is an unknown, not a failure. The write may have happened. An agent that
retries anyway creates a duplicate; an agent that reports "done" anyway may be
reporting something that never landed. Oncer records each write before it runs,
treats an unclear outcome as `UNKNOWN`, and checks the real system with a probe
before anything is tried again.

![oncer demo: a timed-out create, three ways](demo.gif)

```bash
pip install oncer
oncer demo
```

- [Quickstart](quickstart.md): install, guard one function, see its timeline.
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
