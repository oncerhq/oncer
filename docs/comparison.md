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

**Durable execution (Temporal, DBOS, Restate and others).** These make workflows
survive crashes and restarts: a step that completed isn't run again, and a
workflow picks up where it stopped. Whether a step's external write happened,
when the step itself was cut off, is left to you. Oncer is that part, and works
alongside them: wrap the step's external call with Oncer, and let the engine
handle the workflow.

**Pre-execution guardrails.** These decide whether an action should happen at
all: policy checks, approvals, limits. Oncer finds out whether an approved action
did happen, and reports it honestly. Use both: the guardrail before, Oncer around
the call.

**Unique constraints.** These work inside your own database, where you control
the schema and the transaction. The write Oncer checks is in someone else's
system, where you can't add a constraint and the write may have happened even
though your call failed.
