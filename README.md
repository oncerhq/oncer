# Oncer

Oncer makes AI agents' actions in other systems happen exactly once and report
honestly. Every action returns `COMMITTED`, `FAILED` or `UNKNOWN`, never a guess.

Status: pre-release. The API may change before 0.1.

To see it work, run `python -m oncer.demo`. It takes about 30 seconds and nothing
leaves your machine.

## Example

```python
import oncer

@oncer.action(
    type="crm.create_contact",
    keys=lambda contact: {"email": contact.email},
    probe=find_contact_by_email,  # returns oncer.ProbeResult
    external_ref=lambda response: response["id"],
    sensitive_fields=["phone"],
)
async def create_contact(contact: Contact) -> dict:
    return await crm.contacts.create(contact.model_dump())

result = await create_contact(contact)
result.status         # COMMITTED, FAILED or UNKNOWN
result.agent_message  # what the agent may tell the user
```

`await create_contact.run(contact)` does the same and is typed as
`OncerResult[dict]`; use it when your type checker should know the result type.
From plain (non-async) code use `create_contact.run_sync(contact)`, or
`oncer.sync.wrap(function, ...)`.

When a call's outcome is unclear (a timeout, a lost connection), Oncer runs the
probe. If the probe finds the record, the action is `COMMITTED`; if it confirms
nothing was saved, Oncer calls again, up to 3 attempts in all
(`auto_retry_after_not_found=2`, the default). It never retries without that
confirmation.

Many systems take a few seconds before a new record shows up in search, so Oncer
waits `visibility_delay` seconds (default 5) before probing. Set it to at least
the longest delay you see in the real system; too short, and a probe can miss a
record that exists. A probe receives the same arguments as the action, plus
`ctx` if it declares a `ctx` parameter. If a probe raises, Oncer logs a warning,
reports `UNKNOWN` and probes again on the next run.

The probe is optional. Without one, the business keys still stop repeats and
races, but an unclear outcome can't be checked automatically: the result is
`UNKNOWN` with `result.needs_human` set, and the agent is told not to call again.
The same happens when a probe finds something ambiguous. Once a person has
checked the real system, settle it:

```python
await oncer.resolve(action_id, committed=True, by="jay", note="saw it in the CRM")
```

`committed=False` marks it `FAILED`, so the next run tries again.

## Mark validation errors as definitive

Oncer can't know whether an exception means "the system rejected this" or "we
don't know what happened", so **an unclassified exception makes the action
`UNKNOWN`**, never `FAILED`. That is the safe default, but it means a plain
validation error (a malformed phone, a 422) blocks retries until a probe or a
human resolves it.

Tell Oncer which errors are definite rejections, in either of two ways:

```python
# 1. Raise DefinitiveFailure from the action.
if response.status_code == 422:
    raise oncer.DefinitiveFailure("CRM rejected the contact")

# 2. Or classify errors when declaring it.
@oncer.action(
    ...,
    classify_error=lambda error: (
        oncer.classify_http_status(error.response.status_code)
        if isinstance(error, httpx.HTTPStatusError)
        else None  # None: keep the default (UNKNOWN)
    ),
)
```

A `FAILED` action can be called again, including with a corrected payload.

## Shared resources and crashes

Each run holds a lease on its action, renewed in the background, so two workers
never run the same action at once. If a worker dies mid-call, its lease expires
and the action becomes `UNKNOWN`; the next run probes it instead of repeating it.
The next process to open the store logs a line such as
`oncer: recovered 1 stuck action`. Call `await oncer.recover()` to run this check
yourself.

When several actions share something that can only do one thing at a time, such
as one browser session per account, declare it:

```python
@oncer.action(
    ...,
    lease_keys=lambda task: [f"account:{task.account_id}"],
    lease_wait=10.0,  # seconds to wait for the resource
)
```

If it stays busy, the result is `FAILED` with `reason="busy"` and
`retryable=True`: nothing was done, and calling again is safe. Only a hash of each
key is stored.

## Browser actions

For systems without an API, `oncer[browser]` drives a web form with Playwright
and checks the result by searching the UI:

```python
from urllib.parse import quote

from oncer.connectors.browser import classify_browser_error, search_probe, submit_form

@oncer.action(
    type="crm.create_opportunity",
    keys=lambda opp: {"email": opp.email},
    probe=lambda opp, ctx: search_probe(
        context,  # the logged-in session; the probe opens its own tab
        url=f"/opportunities?email={quote(opp.email)}",
        rows="table.results tr.result",  # 0: not found, 1: found, 2+: ambiguous
        external_ref=lambda row: row.get_attribute("data-id"),
    ),
    classify_error=classify_browser_error,
    lease_keys=lambda opp: [f"account:{login}"],  # one run per session at a time
)
async def create_opportunity(opp: Opportunity) -> str:
    page = await context.new_page()
    try:
        return await submit_form(
            page,
            url="/opportunities/new",
            fields={"#name": opp.name, "#email": opp.email},
            submit="button[type=submit]",
            confirmed="#saved-id",  # shown once the save went through
            rejected=".form-error",  # shown when the form was refused
        )
    finally:
        await page.close()
```

A failure before the submit click is a definite `FAILED`. From the moment the
click is attempted, anything other than the `confirmed` or `rejected` element
appearing in time makes the action `UNKNOWN`, and the probe settles it.

The repository includes a small demo CRM with faults you can switch on (slow,
lost or failed saves, delayed search results), for trying this out:
`uv run python -m apps.demo_crm`, then log in as demo/demo at
http://127.0.0.1:8100/login.

## Storage

Oncer stores its ledger in SQLite by default: `oncer.db` in the working
directory, created on first use with a log line that says where. No
`configure()` call is needed to start. In production, set `ONCER_STORE` to one
fixed path or a Postgres URL, so every process shares one ledger. SQLite suits
one machine. When workers run on several machines, use Postgres:

```bash
pip install 'oncer[postgres]'
```

```python
oncer.configure(store="postgresql://user:password@host:5432/database")
```

or set `ONCER_STORE` to the same URL. Oncer creates its tables on first use, and
lease expiry follows the database's clock, so workers agree on it even if their
own clocks drift.

Behind a connection pooler in transaction mode (PgBouncer, or the poolers in
front of Supabase and Neon), turn off prepared statements, which those poolers
can't keep:

```python
oncer.configure(store="postgresql://...?prepared_statements=false")
```

Poolers are supported this way, but so far Oncer is tested against plain Postgres
only.

## Results and stored data

- `result.value` is the raw return value, in memory only. It is never stored, and
  it is redacted in every serialised form (`model_dump`, `model_dump_json`, `repr`,
  `str`).
- Calling an already `COMMITTED` action again doesn't call the system again. It
  returns `value=None` plus the stored `external_ref` and `evidence`.

## Command line

```bash
oncer list --status UNKNOWN              # what needs attention
oncer timeline <action_id>               # what happened to one action
oncer resolve <action_id> --committed --by jay --ref c_123 --note "saw it in the CRM"
oncer recover                            # stuck actions of dead workers -> UNKNOWN
oncer shadow-report --since 7d           # what shadow mode would have caught
oncer mcp-proxy --config oncer-mcp.toml  # the MCP proxy (see Use with MCP)
```

Every command reads the ledger from `--store`, else `ONCER_STORE`, else
`./oncer.db`, and never creates one (except `mcp-proxy`, which writes to it). A
store is a file path (`oncer.db`, `~/ledgers/oncer.db`), a `sqlite:///` URL or a
`postgresql://` URL. Errors are one line; add `--debug` to see the traceback. `--json` prints machine-readable output for
`list`, `timeline` and `shadow-report`.

`shadow-report` counts the repeat calls, races and uncertain writes Oncer would
have stopped. To see what actually happened, add `--probe --import yourapp.tools`:
it imports the module that declares your actions and runs each flagged action's
probe, reporting how many really created duplicates. To use `--probe`, run shadow
mode with `store_payload=True`; the report lists any actions it couldn't check and
why. Probing only records evidence. Add `--apply` to also move `UNKNOWN` actions
exactly as enforce mode would. One exception: a probe that ran on a payload with
redacted (sensitive) values is never trusted to move an action; that action is
flagged for a person instead. Empty sensitive values are stored as they are, so
only real values are redacted.

## Use with MCP

`oncer mcp-proxy` puts Oncer in front of any MCP server, with no change to your
agent's code. It sits between the MCP client (Claude Desktop, Claude Code, the
OpenAI Agents SDK, any MCP client) and one upstream server. Everything passes
through untouched, except the tools you mark as writes, which go through the
ledger.

```bash
pip install 'oncer[mcp]'
oncer mcp-proxy --config oncer-mcp.toml            # add --shadow to only record
```

```toml
store = "oncer.db"             # a file path, or postgresql://...
mode = "enforce"               # the default; "shadow" only records

[upstream]                     # a command (stdio), or url = "https://..." (+ headers)
command = "npx"
args = ["-y", "your-crm-mcp-server"]
env = { CRM_TOKEN = "${CRM_TOKEN}" }   # ${NAME} comes from your environment

[[write]]
tool = "create_contact"
key = ["email"]                # the arguments that identify this write
sensitive_fields = ["phone"]
external_ref = "id"            # where the new record's ID is in the result

[write.probe]                  # how to check whether it happened
tool = "search_contacts"
arguments = { query = "email" }  # probe argument = the write's argument
results = "results"            # the list of records in the probe's result
match = { email = "email" }    # only records whose email matches count
external_ref = "id"
```

The action ID comes from the `key` arguments only, never from the MCP request ID
or the model's tool call ID, which change on every retry. So a model that calls
`create_contact` again with the same email, in a later turn, doesn't create a
second contact: it's told the write was already done, with the action ID and when.

When the outcome is unclear (a timeout, a lost connection, or an error result that
says "timed out"), the proxy runs the probe: one matching record means it happened,
none means it's safe to try once more, several mean a person must look. Without a
probe, a person decides (`oncer resolve`); the proxy never tells the model to try
again. Every reply ends with one plain sentence saying whether the write happened,
didn't, or is unknown. It starts "Oncer (the write guard between you and <server>):"
so the model doesn't take it for the server's words, and the server's own error
text is labelled as the server's. `_meta["io.oncer/result"]` has the status.

Other `[[write]]` settings: `type` (default `mcp.<tool>`), `timeout` (60s),
`visibility_delay`, `lease_ttl`, `lease_wait`, `auto_retry_after_not_found`,
`uncertain_errors` (error text, matched as whole words, that means "unknown"),
`store_payload`, `store_result` (keep the redacted result so a repeat can return
it; by default only the reference is kept), and `inject_key`
(`{ argument = "idempotency_key", meta = true }`) for servers that accept
idempotency keys.
`normalize = { email = "lower", name = "casefold-strip" }` makes spellings of a key
argument count as the same write (`lower`, `strip`: trim and collapse spaces,
`casefold-strip`: both); the upstream still receives what the model sent.

On startup the proxy prints one line on stderr saying which mode it's in:
`oncer mcp-proxy: enforcing (ledger: ...)`, or `oncer mcp-proxy: SHADOW MODE:
observing only, nothing is blocked (...)`. `oncer list` shows each action's mode.

To try it on a live agent first, use `--shadow` (or `mode = "shadow"`): every call is
forwarded unchanged and recorded. After a week, `oncer shadow-report --probe --mcp-config oncer-mcp.toml`
tells you how many duplicates you actually had; it runs only the probe tools. Set
`store_payload = true` for that.

To add it to Claude Desktop, edit `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "crm": {
      "command": "uvx",
      "args": ["--from", "oncer[mcp]", "oncer", "mcp-proxy",
               "--config", "/absolute/path/to/oncer-mcp.toml"]
    }
  }
}
```

For Claude Code:

```bash
claude mcp add crm -- uvx --from "oncer[mcp]" oncer mcp-proxy --config /absolute/path/to/oncer-mcp.toml
```

Clients differ in what they pass to the model. When a result has structured
content, Claude Code and Claude Desktop give the model only that, not the text
blocks; for error results, only the text. The OpenAI Agents SDK gives the model
the text, unless `use_structured_content=True`, then only the structured content.
So Oncer's sentence goes wherever the model will look:

- Replies that need a person, or say a write didn't happen or is unknown, are
  error results with no structured content: every client shows their text.
- If a write tool declares an output schema, clients reject a success without
  matching structured content. When the original result can't be shown (a repeat,
  or a write a probe confirmed), the proxy shows the record its probe finds, or the
  kept result with `store_result = true`, with Oncer's sentence added under an
  `oncer` key. The found record is never stored.
- If there's no record to show, or the schema has no room for the `oncer` key
  (`additionalProperties: false`), the reply is an error result whose text says the
  write did happen.

`examples/mcp_proxy/` has a working config for the demo CRM's MCP server. From a
checkout of this repository:

```bash
uv run python -m apps.demo_crm                    # the CRM (http://127.0.0.1:8100)
uv run --extra mcp oncer mcp-proxy --config examples/mcp_proxy/oncer-mcp.toml
```

## Benchmark

The benchmark runs the same create call two ways against the bundled demo CRM, which
has no idempotency support: a plain retry loop (up to 3 attempts, retrying timeouts,
lost connections and 5xx), and the same call wrapped by Oncer with a search probe.
It counts what actually exists in the CRM, not what each runner believes.

Across 8 scenarios × 100 runs (20% of calls faulted, excluding the misconfigured-wait row): naive retries created 601 duplicates, 1 lost action and 2 wrong reports; Oncer created 0 duplicates, 1 lost action and 0 wrong reports, and flagged 0 outcomes for a human.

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
| Misconfigured: search wait shorter than the system's delay | 16 / 0 | 16 / 0 / 0 |

"Lost" means the run ended with no record; Oncer reported every one of its lost runs
to the agent as `FAILED`. The last row is deliberately misconfigured: Oncer's search
wait is shorter than the CRM's delay, so a probe can miss a record that exists. The
full table, the definitions and how to reproduce it are in
[docs/benchmark.md](docs/benchmark.md).

## License

Apache-2.0
