# Shadow mode

Shadow mode lets you see what Oncer would catch on a live agent before it changes
anything. Every call goes through exactly as it would without Oncer: same
arguments, same result, same exceptions, same number of calls. Oncer only records.

```python
--8<-- "snippets/shadow.py"
```

Turn it on per action (`mode="shadow"`), for the whole process
(`oncer.configure(mode="shadow")`), with `ONCER_MODE=shadow`, or for the MCP proxy
with `--shadow`.

In shadow mode Oncer records, for each call, what it would have done: a repeat of
a write that already succeeded, a race with another worker on the same action, an
unclear outcome it would have marked `UNKNOWN`, a payload conflict. It never waits
for the visibility delay inline, so it never slows the caller.

`create_contact.run(...)` and `.run_sync(...)` work in shadow mode too. They make
the same untouched call and return an `OncerResult` wrapping its value, with
`status` `COMMITTED` and `result.shadow` set to `True`: the call went through
as-is, and Oncer neither blocked a duplicate nor checked the outcome. If the
function raises, the exception reaches the caller unchanged, as with a direct
call.

## The report

After a few days, or a week:

```bash
oncer shadow-report --since 7d
```

It counts the repeat calls, races and uncertain writes Oncer would have stopped,
with example action IDs. To see which uncertain writes actually created
duplicates, let the report run each action's probe:

```bash
oncer shadow-report --since 7d --probe --import yourapp.tools
oncer shadow-report --since 7d --probe --mcp-config oncer-mcp.toml
```

`--import` imports the module that declares your actions; `--mcp-config` runs
the proxy's probe tools over a read-only session (write tools are never called).
Either way, run shadow mode with `store_payload=True` (or `store_payload = true`
in the proxy config), so the probe has the arguments. Probing only records
evidence; `--apply` also moves `UNKNOWN` actions as enforce mode would. A probe
on a payload with redacted (sensitive) values is never trusted to move an action:
it's flagged for a person instead.

## Bounding the visibility delay

Shadow mode doesn't time your system's search delay by itself, but its
timelines bound it. `oncer timeline <action_id>` shows when each call was made and
when each probe ran, with what it found. A probe that found the record 3 seconds
after the call means the delay was at most 3 seconds. A `not_found` at 1 second
for a write that did happen means it was more than 1. Set `visibility_delay`
comfortably above the longest delay you see before you switch to enforce.

## Switching to enforce

Remove `mode="shadow"` (or `--shadow`). Keys, probes and the ledger stay the same,
so what shadow mode recorded carries over.

Code that calls `.run()` keeps working unchanged; `result.shadow` becomes `False`.
One difference to plan for: in enforce mode `.run()` no longer raises the
function's errors but returns them as a `FAILED` or `UNKNOWN` result.
