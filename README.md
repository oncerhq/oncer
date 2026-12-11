# Oncer

**Agents guess. Oncer checks.**

Reliable writes for AI agents that act on real systems. When a call
errors, times out or hangs, Oncer finds out whether the write actually
happened before anything is retried.

Recorded before it runs · Checked against the real system · Unclear
cases go to a person

Works with any API or MCP server, and with browser agents.

[oncer.dev](https://oncer.dev) · [Docs](https://docs.oncer.dev) ·
[Benchmark](https://docs.oncer.dev/benchmark/)

Oncer is open source (Apache-2.0). Running agents in production and want
help getting it right? I'd love to talk: [jay@oncer.dev](mailto:jay@oncer.dev)

## The problem

Your agent's save errored, timed out or hung. Did it happen? An unclear result
means "can't tell yet", not "it didn't".

- **Phantom failure:** it happened, but the agent thinks it didn't. It
  retries, and now there are two records, two emails, two orders.
- **Phantom success:** the agent says "done", but it didn't happen.

Idempotency keys help where the system supports them. Most systems agents write
into don't, and an agent's retry often arrives with a new key.

## Checking first isn't enough

The usual fix is to search before retrying. But many systems show a new record
in search only after a delay (an index refresh, a read replica, a cache), so a
search right after a timeout says "not found" for a write that happened, and the
retry makes the duplicate. Oncer waits until search can see the write, then
checks. More in [Why checking first isn't enough](https://docs.oncer.dev/check-then-retry/).

![oncer demo: the same timed-out create, three ways](https://docs.oncer.dev/demo.gif)

*`oncer demo`: a CRM saves a contact, then times out. Retrying creates a
duplicate. Checking first still does: search hasn't caught up, so it says "not
found". Oncer can't tell yet, so it doesn't retry: it waits until search can see
the record, checks, finds it. It happened, and there's one record.*

## Quickstart

```bash
pip install oncer  # requires Python 3.11+
oncer demo        # a few seconds, offline
```

If pip says `from versions: none`, it found no release for your Python:
check that `python --version` is 3.11 or newer, and upgrade pip
(`python -m pip install -U pip`).

Wrap a function: say which arguments identify the write (`keys`) and how to look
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
    external_ref=str,  # the call returns the new record's ID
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
claude mcp add crm -e CRM_TOKEN=your-token -- uvx --from "oncer[mcp]" oncer mcp-proxy --config /absolute/path/to/oncer-mcp.toml
```

MCP clients start the proxy with a minimal environment, so pass the secrets your
config reads (here `${CRM_TOKEN}`) with `-e`, or in Claude Desktop with an `env`
block:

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

The [config reference](https://docs.oncer.dev/mcp-proxy/) shows how to mark write
tools and their probes.

Start in shadow mode to see how often this is already happening: Oncer only
records, and `oncer shadow-report` shows what it would have caught.

## How Oncer finds out

Oncer puts a write-ahead intent record in front of every external write, keyed
by a deterministic ID derived from business data, never from the request or the
model. A lease with fencing tokens keeps one worker on an action at a time. An
ambiguous outcome is held as `UNKNOWN` and settled by a probe against the system
of record, run only after its read-visibility window has passed, so a stale "not
found" is never trusted. What a probe can't settle is escalated to a person, not
retried.

```
record intent ──▶ call the system ──▶ clear answer ──▶ COMMITTED or FAILED
                        │
               timeout, lost reply
                        ▼
                     UNKNOWN ──▶ wait for search ──▶ probe
                                                       ├── found ─────▶ COMMITTED
                                                       ├── not found ─▶ retried (up to 2 times), then FAILED
                                                       └── unsure ────▶ UNKNOWN, needs a person
```

- **Intent first.** Every write is recorded in a ledger (SQLite or Postgres)
  before the call, so a crash at any point leaves a record to recover.
- **IDs from business keys.** The action ID comes from keys you declare (an email,
  an order number), never from model output. A repeat finds the same row and
  doesn't call the system again.
- **Check before acting, one worker at a time.** The probe runs before the first
  call, and a lease stops two workers or agents from running one action at once.
- **An unclear result is "can't tell yet".** Oncer waits for the system's search to catch
  up, then probes. It retries only after the probe confirms nothing was saved.

## What the agent is told

Never a bare "success". Each result carries a status and a message for the model:

- **It happened** (`COMMITTED`): "The action completed. You may confirm it to the user."
- **It didn't** (`FAILED`): "The action did not happen. You may retry or tell the user it failed."
- **Can't tell yet** (`UNKNOWN`): "Do not call this tool again. Tell the user the result is being verified."

## Benchmark

**On timeouts, lost replies and crashes, naive retries created 101 duplicates,
check-then-retry 14 and Oncer 0. Counting repeated calls and races too: 601,
192–277 and 0.** 8 scenarios × 100 runs, 20% of calls faulted, against a demo CRM
that accepts duplicates. Check-then-retry is the naive loop plus a search by email
after each failure, and before calling where the job may already have run.

| Scenario | Naive: duplicates / lost | Check then retry: duplicates / lost | Oncer: duplicates / lost / flagged for a human |
|:---|---:|---:|---:|
| Agent repeats the call after success | 100 / 0 | 0 / 0 | 0 / 0 / 0 |
| 5 agents race on one action | 400 / 0 | 178–263 / 0 | 0 / 0 / 0 |
| Response lost after save | 24 / 0 | 0 / 0 | 0 / 0 / 0 |
| Error returned after save | 22 / 0 | 0 / 0 | 0 / 0 / 0 |
| Save slower than timeout | 30 / 0 | 0 / 0 | 0 / 0 / 0 |
| Request lost before save | 0 / 1 | 0 / 1 | 0 / 1 / 0 |
| Crash mid-call, then restart | 9 / 0 | 0 / 0 | 0 / 0 / 0 |
| Search lags behind saves | 16 / 0 | 14 / 0 | 0 / 0 / 0 |

The CRM is simulated, with injected faults, so the result is reproducible. The
race has no injected faults, so check-then-retry's count there depends on timing:
178–263 is the range over five runs with seed 1. Real-world numbers come from
shadow mode on your own system.

Run it yourself from a checkout with `uv run oncer bench` (about a minute).
Definitions, the full table, every scenario and what a misconfigured wait does are
in the [benchmark docs](https://docs.oncer.dev/benchmark/).

## Limits

- **No duplicates only where a probe can check the real system.** Without a
  probe, or when it can't tell, Oncer still stops repeats and races by key, but
  an unclear outcome stays "can't tell yet" (`UNKNOWN`) and needs a person
  (`oncer resolve`).
- **The probe adds latency on uncertain writes:** after a timeout Oncer waits
  `visibility_delay` (5s by default) before probing. Writes that clearly happened
  or clearly didn't aren't slowed, apart from one read before acting.
- **The result depends on configuration:** a search wait shorter than the
  system's delay lets duplicates through (see the
  [benchmark](https://docs.oncer.dev/benchmark/#what-happens-if-oncer-is-misconfigured)).
- **Late commits.** If the system commits a write after Oncer's wait has ended,
  the probe can miss it and the retry makes a duplicate. Set `visibility_delay`
  to cover how long writes can take to land, and where the API accepts an
  idempotency key, pass Oncer's stable key (`ctx.action_id`, or `inject_key` in
  the MCP proxy) so the system recognises the retry.
- **The benchmark uses the real clock**, so a very busy machine can add timeouts
  nobody chose; it warns when that happens.

More in [Limits and FAQ](https://docs.oncer.dev/limits-faq/).

## How it compares

- **Idempotency keys:** use them where the API has them. Oncer can supply the
  key: one that stays the same across an agent's retries and restarts.
- **Agent idempotency libraries:** they store results by key, so a repeated call
  does nothing. Oncer does that too, and also settles the case where nobody knows
  whether the write landed.
- **Durable execution (Temporal, DBOS, Restate):** these make workflows survive
  crashes and restarts, and leave it to you to know whether a step's external
  write happened. Oncer is that part, and works alongside them.
- **Pre-execution guardrails:** these decide whether an action should happen.
  Oncer finds out whether an approved action did.
- **Unique constraints:** these work only inside your own database. The write
  Oncer checks is in someone else's system.

## Docs

[Quickstart](https://docs.oncer.dev/quickstart/) ·
[Why checking first isn't enough](https://docs.oncer.dev/check-then-retry/) ·
[Concepts](https://docs.oncer.dev/concepts/) ·
[Choosing a key](https://docs.oncer.dev/keys/) ·
[Writing a probe](https://docs.oncer.dev/writing-a-probe/) ·
[MCP proxy](https://docs.oncer.dev/mcp-proxy/) ·
[CLI](https://docs.oncer.dev/cli/) ·
[Shadow mode](https://docs.oncer.dev/shadow-mode/) ·
[Comparison](https://docs.oncer.dev/comparison/)

## License

Apache-2.0
