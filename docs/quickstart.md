# Quickstart

## See it first

```bash
pip install oncer               # requires Python 3.11+
oncer demo --naive              # on a timeout, call again
oncer demo --check-then-retry   # on a timeout, search first, then call again
oncer demo                      # Oncer
oncer timeline last --demo      # what Oncer did, step by step
```

Each run creates one contact in an in-memory CRM that saves the record, then
never answers. Like many real systems, its search shows a new record only after a
delay (1 second). The first two runs end with two records; the Oncer run finds
out it happened and ends with one, reported as `COMMITTED`. Nothing leaves your machine.

If pip says `from versions: none`, it found no release for your Python:
check that `python --version` is 3.11 or newer, and upgrade pip
(`python -m pip install -U pip`).

## Wrap your own function

Declare which arguments identify the write (`keys`), and how to look for it in
the real system (`probe`). This uses the demo's CRM, so it runs as it is:

```python
--8<-- "snippets/quickstart.py"
```

```text
COMMITTED c_1
The action completed. You may confirm it to the user.
```

The first call saved the contact and then timed out. Oncer couldn't tell yet, so
it didn't retry: it marked the action `UNKNOWN`, waited `visibility_delay` for search to catch up, ran the
probe, found `c_1` and reported `COMMITTED`. `external_ref=str` turns the
function's return value into `result.external_ref`, so a call that succeeds
cleanly returns the ID too, not only one a probe found. Run the script again and the CRM
isn't called at all: the ledger already says this contact was created.

On first use Oncer creates its ledger, `oncer.db` in the working directory, and
logs where. See what happened:

```bash
oncer list
oncer timeline last
```

In production, set `ONCER_STORE` to one fixed path, or to a Postgres URL when
workers run on several machines (`pip install 'oncer[postgres]'`), so every
process shares one ledger.

## Give the agent the result

`result.status` is `COMMITTED`, `FAILED` or `UNKNOWN`, and `result.agent_message`
says what the agent may tell the user. Return both to the model as the tool's
result, for example `str(result)` or `result.model_dump_json()`. The raw return
value (`result.value`) is never stored; when the result is serialised, secrets
and the fields you declare in `sensitive_fields` are masked in it.

From plain (non-async) code use `create_contact.run_sync(...)`.

## Next

- No code to change? Use the [MCP proxy](mcp-proxy.md).
- Not ready to enforce? Start in [shadow mode](shadow-mode.md).
- Write the probe for your system: [Writing a probe](writing-a-probe.md).
