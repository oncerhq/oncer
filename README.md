# Oncer

**Oncer stops AI agents from repeating writes when a call times out, for systems
without idempotency keys: portals, ERPs, EHRs, CRMs and web forms.**

[oncer.dev](https://oncer.dev) · [Docs](https://docs.oncer.dev) ·
[Benchmark](docs/benchmark.md) · Apache-2.0

Oncer is open source and stays that way. Running agents in production as a team?
See [For teams](#for-teams).

## The problem

Your agent's save timed out. Did it happen? A timeout is an unknown, not a failure.

- **Phantom failure:** the write happened, but the agent thinks it didn't. It
  retries, and now there are two records, two emails, two orders.
- **Phantom success:** the agent says "done", but the write never landed.

Idempotency keys solve this where the system supports them. Most portals, ERPs,
EHRs and older CRMs don't.

![oncer demo: the same timed-out create, three ways](docs/demo.gif)

*`oncer demo`: a CRM saves a contact, then times out. Retrying creates a
duplicate. Searching first and then retrying still does, because search hasn't
caught up yet. Oncer marks the call `UNKNOWN`, waits out the delay, probes, finds
the record: `COMMITTED`, one record.*

## Quickstart

```bash
pip install oncer
oncer demo        # a few seconds, offline
```

Guard a function: say which arguments identify the write (`keys`) and how to look
for it in the real system (`probe`). This runs as it is, against the demo's CRM:

```python
import asyncio

import oncer
from oncer.demo import Contact, DemoCrm, Timing

crm = DemoCrm(Timing())  # saves, then times out on the first call; search lags 1s


def find_contact(contact: Contact) -> oncer.ProbeResult:
    found = crm.search(contact.email)
    if len(found) == 1:
        return oncer.ProbeResult.found(found[0])
    return oncer.ProbeResult.ambiguous() if found else oncer.ProbeResult.not_found()


@oncer.action(
    type="crm.create_contact",
    keys=lambda contact: {"email": contact.email.lower()},
    probe=find_contact,
    visibility_delay=1.5,  # at least the time search takes to show a new record
)
async def create_contact(contact: Contact) -> str:
    return await crm.create(contact)


ana = Contact(name="Ana Souza", email="ana@example.com")
result = asyncio.run(create_contact.run(ana))
print(result.status, result.external_ref)  # COMMITTED c_1
print(result.agent_message)
```

Then `oncer timeline last` shows what happened, step by step.

No code to change? Put the MCP proxy in front of your MCP server:

```bash
claude mcp add crm -- uvx --from "oncer[mcp]" oncer mcp-proxy --config /absolute/path/to/oncer-mcp.toml
```

The [config reference](https://docs.oncer.dev/mcp-proxy/) shows how to mark write
tools and their probes.

**Try it in shadow mode first:** with `mode="shadow"` (or `--shadow` on the proxy)
Oncer only records, then `oncer shadow-report` shows what it would have caught.

## How it works

```
record intent ──▶ call the system ──▶ clear answer ──▶ COMMITTED or FAILED
                        │
               timeout, lost reply
                        ▼
                     UNKNOWN ──▶ wait for search ──▶ probe
                                                       ├── found ─────▶ COMMITTED
                                                       ├── not found ─▶ FAILED, retry is safe
                                                       └── unsure ────▶ UNKNOWN, needs a person
```

- **Intent first.** Every write is recorded in a ledger (SQLite or Postgres)
  before the call, so a crash at any point leaves a record to recover.
- **IDs from business keys.** The action ID comes from keys you declare (an email,
  an order number), never from model output. A repeat finds the same row and
  doesn't call the system again.
- **Check before acting, one worker at a time.** The probe runs before the first
  call, and a lease stops two workers or agents from running one action at once.
- **Timeouts are `UNKNOWN`.** Oncer waits for the system's search to catch up,
  then probes. It retries only after the probe confirms nothing was saved.
- **Honest results.** The agent gets `COMMITTED`, `FAILED` or `UNKNOWN`, with a
  message saying what it may tell the user. Never a bare "success".

## Benchmark

Across 8 scenarios × 100 runs, with 20% of calls faulted, against a demo CRM with
no idempotency support: **naive retries created 601 duplicates; Oncer created 0.**

| Scenario | Naive: duplicates / lost | Oncer: duplicates / lost / flagged for a human |
|:---|---:|---:|
| Agent repeats the call after success | 100 / 0 | 0 / 0 / 0 |
| 5 agents race on one action | 400 / 0 | 0 / 0 / 0 |
| Response lost after save | 24 / 0 | 0 / 0 / 0 |
| Error returned after save | 22 / 0 | 0 / 0 / 0 |
| Save slower than timeout | 30 / 0 | 0 / 0 / 0 |
| Request lost before save | 0 / 1 | 0 / 1 / 0 |
| Crash mid-call, then restart | 9 / 0 | 0 / 0 / 0 |
| Search lags behind saves | 16 / 0 | 0 / 0 / 0 |

### What happens if Oncer is misconfigured

The same system twice (a lost response, and search that shows new records 2s
after saving), with only Oncer's search wait changed:

| Setup | Naive: duplicates / lost | Oncer: duplicates / lost / flagged for a human |
|:---|---:|---:|
| Search wait longer than the system's delay (2.5s) | 16 / 0 | 0 / 0 / 0 |
| Misconfigured: search wait shorter than the system's delay (0.5s) | 16 / 0 | 16 / 0 / 0 |

A probe can't see a record before the system shows it: set `visibility_delay` to
at least the system's delay, or run shadow mode first to measure it.

Run it yourself from a checkout with `uv run oncer bench` (about 30 seconds).
Definitions, the full table and every scenario are in
[docs/benchmark.md](docs/benchmark.md).

## Honest limits

- **Exactly-once only where a probe can check the real system.** Without a probe,
  or when it can't tell, Oncer still stops repeats and races by key, but an
  unclear outcome is `UNKNOWN` and needs a person (`oncer resolve`).
- **The probe adds latency on uncertain writes:** after a timeout Oncer waits
  `visibility_delay` (5s by default) before probing. Clear successes and failures
  aren't slowed, apart from one read before acting.
- **The benchmark uses the real clock**, so a very busy machine can add timeouts
  nobody chose; it warns when that happens.

More in [Limits and FAQ](https://docs.oncer.dev/limits-faq/).

## How is this different from...?

- **Idempotency keys:** use them when the API supports them; the system
  deduplicates for you. Oncer is for when it doesn't.
- **Durable execution (Temporal, DBOS, Dex):** these make workflows survive
  crashes and restarts, and leave the side effects inside a step for you to make
  idempotent. Oncer is that part, and works alongside them.
- **Pre-execution guardrails (e.g. Salus):** these decide whether an action
  should happen. Oncer makes sure an approved action happens once.
- **Dedup libraries and unique constraints:** these work only inside your own
  database. The duplicate Oncer stops is in someone else's system.

## Docs

[Quickstart](https://docs.oncer.dev/quickstart/) ·
[Concepts](https://docs.oncer.dev/concepts/) ·
[Choosing a key](https://docs.oncer.dev/keys/) ·
[Writing a probe](https://docs.oncer.dev/writing-a-probe/) ·
[MCP proxy](https://docs.oncer.dev/mcp-proxy/) ·
[CLI](https://docs.oncer.dev/cli/) ·
[Shadow mode](https://docs.oncer.dev/shadow-mode/) ·
[Why check-then-retry isn't enough](https://docs.oncer.dev/check-then-retry/)

## For teams

Oncer is Apache-2.0 and stays that way. We're building tools for teams running
agents in production: a hosted ledger, a review queue for actions that need a
person, and an audit trail. None of these are available yet; we're working with a
few design partners now. Contact: [jay@oncer.dev](mailto:jay@oncer.dev).

## License

Apache-2.0
