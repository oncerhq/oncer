# Limits and FAQ

## Limits

- **No duplicates only where a probe can check the real system.** Without a
  probe, or when the probe can't tell (two matching records, a search that
  errors), Oncer still stops repeats and races by key, but an unclear outcome
  stays "can't tell yet" (`UNKNOWN`) and needs a person. Send-and-forget systems
  with no way to read back (some email and SMS gateways, fire-and-forget
  webhooks) are never sent twice, but an unclear send stays "can't tell yet"
  until a person settles it.
- **The probe adds latency on uncertain writes.** After a timeout, Oncer waits
  `visibility_delay` (5s by default) before probing. Every call with a probe also
  makes one read before acting. Writes that clearly happened or clearly didn't
  aren't slowed otherwise.
- **The guarantee depends on configuration.** A `visibility_delay` shorter than
  the system's search delay lets a probe miss a record that exists. The
  [benchmark](benchmark.md) shows what that does.
- **Late commits.** If the system commits a write after Oncer's wait has ended,
  the probe can miss it and the retry makes a duplicate. Set `visibility_delay`
  to cover how long writes can take to land, and where the API accepts an
  idempotency key, pass Oncer's stable key (`ctx.action_id`, or `inject_key` in
  the [MCP proxy](mcp-proxy.md)) so the system recognises the retry.
- **The benchmark uses the real clock.** Timeouts and delays are real seconds on
  your machine. A very busy machine can add timeouts nobody chose; the benchmark
  warns when that happens.
- **A wrong key is a wrong guarantee.** Too narrow a key blocks a real second
  write; too wide lets a reworded repeat through. See
  [Choosing a key](keys.md).
- **Clocks.** The visibility wait compares times written by different processes.
  If two machines' clocks disagree, the wait can be shorter or longer than set.
- **Python only.** Agents in other languages can use the
  [MCP proxy](mcp-proxy.md).

## FAQ

**Does Oncer call my LLM, or need one?** No. The core depends on Pydantic only and
knows nothing about agent frameworks or model providers.

**What does it store?** Action type, business keys, status, attempts, timestamps,
the external reference and a redacted event log. Payloads only with
`store_payload=True`, redacted. Declared sensitive fields and anything that looks
like a secret are redacted before anything is stored, logged or serialised.

**What if the ledger is down?** The write doesn't run: Oncer records the intent
before every call, and won't call without it.

**Can I use it with a system that has idempotency keys?** Yes. Pass Oncer's
action ID as the key: it stays the same across an agent's retries and restarts,
because it comes from business data. Oncer's ledger also outlasts the provider's
key window, and still checks what happened after an unclear result.

**Does it work with LangGraph, the OpenAI Agents SDK, Pydantic AI...?** Yes: wrap
the function your tool calls, or put the MCP proxy in front of the tool's server.
Oncer doesn't care what called it.

**Can I change what the agent is told?** Yes:
`oncer.configure(agent_messages=oncer.AgentMessages(committed=...))`.

**What about undoing a write?** Oncer finds out whether a write happened; it
doesn't roll one back.
