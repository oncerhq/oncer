# How is this different from...?

Oncer does one thing: it finds out whether an agent's write to another system
actually happened, and tells the agent what really happened. Most of the tools
below solve a neighbouring problem, and several work well alongside it.

**Idempotency keys.** Use them where the API has them (Stripe and many modern
APIs do): the system recognises a repeat for you, and that's the strongest
guarantee there is. Oncer can supply the key: one that stays the same across an
agent's retries and restarts, because it comes from business data, not from the
request or the model (`ctx.action_id`, or `inject_key` in the
[MCP proxy](mcp-proxy.md)).

**Agent idempotency libraries.** They store results by key, so a repeated call
does nothing. Oncer does that too, and also settles the case where nobody knows
whether the write landed: a timeout or lost reply is held as "can't tell yet"
and checked against the real system before anything is retried.

**Durable execution (Temporal, DBOS, Dex and others).** These make workflows
survive crashes and restarts: a step that completed isn't run again, and a
workflow picks up where it stopped. Whether a step's external write happened,
when the step itself was cut off, is left to you. Oncer is that part, and works
alongside them: wrap the step's external call with Oncer, and let the engine
handle the workflow.

**Pre-execution guardrails (e.g. Salus).** These decide whether an action should
happen at all: policy checks, approvals, limits. Oncer finds out whether an
approved action did happen, and reports it honestly. Use both: the guardrail
before, Oncer around the call.

**Unique constraints.** These work inside your own database, where you control
the schema and the transaction. The write Oncer checks is in someone else's
system, where you can't add a constraint and the write may have happened even
though your call failed.

## Similar projects

Others are working on the same problem. Each description below is taken from
the project's own README.

- **[OnceOnly](https://github.com/OnceOnly-Tech/onceonly-python)** (Python and
  TypeScript SDKs): an execution and governance layer for AI agents. It offers
  one run per input with the same result every time, crash safety, automatic
  handling of retried calls,
  budget caps, tool permissions, a kill switch and an audit history.
- **[GNL](https://github.com/gnlhq/gnldev)** (TypeScript, on the Vercel AI SDK):
  a durable agent framework in which a side-effecting tool call is never
  silently fired twice. When an outcome is genuinely unknown, for example after
  a crash, it blocks and asks for approval instead of retrying.
- **[agent-recovery-runtime](https://github.com/Ayush-yadav11/agent-recovery-runtime)**
  (Python, with a LangGraph adapter): an action journal with idempotency keys and
  a read-only `inspect` step per tool. An action whose response was lost stays
  `unknown` until inspection finds it or confirms it absent, and only a
  confirmed-absent action can be retried.
