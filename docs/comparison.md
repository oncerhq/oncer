# How is this different from...?

Oncer does one thing: it makes sure a write to another system happens once, and
that the agent reports what really happened. Most of the tools below solve a
neighbouring problem, and several work well alongside it.

**Idempotency keys.** If the API accepts one (Stripe and many modern APIs do), use
it: the system deduplicates for you, and that's the strongest guarantee there is.
Oncer is for systems that don't: portals, ERPs, EHRs, older CRMs, web forms.

**Durable execution (Temporal, DBOS, Dex and others).** These make workflows
survive crashes and restarts: a step that completed isn't run again, and a
workflow picks up where it stopped. The side effects inside a step, such as the
call to an external system, are left for you to make idempotent. Oncer is that
part, and works alongside them: guard the step's external call with Oncer, and
let the engine handle the workflow.

**Pre-execution guardrails (e.g. Salus).** These decide whether an action should
happen at all: policy checks, approvals, limits. Oncer makes sure an approved
action happens once, and that its outcome is reported honestly. Use both: the
guardrail before, Oncer around the call.

**Deduplication libraries and unique constraints.** These work inside your own
database, where you control the schema and the transaction. The duplicate Oncer
stops is in someone else's system, where you can't add a constraint and the
write may have happened even though your call failed.
