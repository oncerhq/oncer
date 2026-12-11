# Oncer

[![CI](https://github.com/oncerhq/oncer/actions/workflows/ci.yml/badge.svg)](https://github.com/oncerhq/oncer/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/oncer)](https://pypi.org/project/oncer/)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](https://pypi.org/project/oncer/)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

**Agents guess. Oncer checks.**

Oncer keeps a record of every write your agent makes to an outside system, and
checks whether it really landed before anything is retried. It's a Python library
and an MCP proxy, and works with any API, any MCP server and browser agents.

[Docs](https://docs.oncer.dev) · [Quickstart](https://docs.oncer.dev/quickstart/) ·
[Benchmark](https://docs.oncer.dev/benchmark/) · [oncer.dev](https://oncer.dev)

![oncer demo: the same timed-out create, three ways](https://docs.oncer.dev/demo.gif)

*`oncer demo`: a CRM saves a contact, then times out. A plain retry creates a
duplicate, and so does checking first, because search hasn't caught up yet.
Oncer waits until search can see the record, finds it, and doesn't retry.*

## Why

When an agent's call errors, times out or hangs, you don't know if the write
happened. Retry, and you might create a second order. Don't, and the agent might
tell the user it's done when nothing was saved.

Idempotency keys help where a system supports them, but most systems agents write
to don't, and agents often send a new key when they retry. Checking before
retrying fixes the simple cases, but search often lags behind saves, and agents
running in parallel all check, find nothing and all write.
[Why checking first isn't enough](https://docs.oncer.dev/check-then-retry/)

## Quickstart

```bash
pip install oncer   # Python 3.11+
oncer demo          # runs offline in a few seconds
```

Wrap the function that writes. Tell Oncer which arguments identify the write
(`keys`) and how to look it up in the real system (`probe`). This runs as is,
against the demo CRM:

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

Then `oncer timeline last` shows each step.

Using MCP? Put the proxy in front of your server. No code changes:

```bash
claude mcp add crm -- uvx --from "oncer[mcp]" oncer mcp-proxy --config /absolute/path/to/oncer-mcp.toml
```

The [MCP proxy docs](https://docs.oncer.dev/mcp-proxy/) cover marking write tools,
probes and passing secrets.

## Safe to try

- **Shadow mode** records every write and reports what Oncer would have done,
  without changing any call. `oncer shadow-report` shows what it would have caught.
- **Your data stays with you.** The ledger is SQLite or a Postgres database you run.
- **Easy to take out.** It's one decorator, or one line in your MCP config.
- **Apache-2.0.** Everything here works in the open-source version.

## How it works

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

- **Intent first.** Every write is recorded before the call, so a crash at any
  point leaves something to recover from.
- **IDs from business data.** The action ID comes from keys you declare, like an
  email or an order number, never from the model. A repeated call finds the same
  action instead of writing again.
- **One worker at a time.** A lease stops two workers or agents from running the
  same action at once.
- **A timeout means "can't tell yet".** Oncer waits for search to catch up, then
  probes, and only retries if nothing was saved. Anything it can't settle goes to
  a person with `oncer resolve`.

The agent never gets a bare "success". Each result comes back as `COMMITTED`,
`FAILED` or `UNKNOWN`, with a message that tells the model what it can say to the
user.

## Benchmark

With plain retries, 98% of faults after a save became duplicates (85 of 87).
Checking first fixed those, but still duplicated 88% of the time when search
lagged, and created 178–263 duplicates when five agents raced. Oncer created none.

This is a simulated CRM with injected faults, 100 runs per scenario. Run it
yourself with `uv run oncer bench`, or see the
[full results](https://docs.oncer.dev/benchmark/).

## Limits

- Oncer can only prevent duplicates where a probe can check the real system.
  Without one, it still stops repeated calls and races, but an unclear result
  stays `UNKNOWN` until a person settles it.
- After a timeout, Oncer waits `visibility_delay` (5s by default) before probing.
  Writes with a clear result only add one read before the call.
- If that wait is shorter than the system's real delay, duplicates get through.
  Shadow mode is how you check your setting.

More in [Limits and FAQ](https://docs.oncer.dev/limits-faq/).

## Docs

[Concepts](https://docs.oncer.dev/concepts/) ·
[Choosing a key](https://docs.oncer.dev/keys/) ·
[Writing a probe](https://docs.oncer.dev/writing-a-probe/) ·
[MCP proxy](https://docs.oncer.dev/mcp-proxy/) ·
[Shadow mode](https://docs.oncer.dev/shadow-mode/) ·
[CLI](https://docs.oncer.dev/cli/) ·
[Comparison](https://docs.oncer.dev/comparison/)

Running agents in production and want help setting this up? Email
[jay@oncer.dev](mailto:jay@oncer.dev).

## License

Apache-2.0
