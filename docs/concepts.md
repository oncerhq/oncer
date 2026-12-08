# Concepts

## Statuses

Every action ends in one of three statuses, with a message for the agent:

| Status | Meaning | The agent is told |
|:---|:---|:---|
| `COMMITTED` | It happened: the system confirmed it, or a probe found it. | It may confirm it to the user. |
| `FAILED` | It didn't happen: the system rejected it, or a probe confirmed nothing was saved. | It may retry or tell the user it failed. |
| `UNKNOWN` | Can't tell yet. | Not to call the tool again; the result is being verified. |

Two more statuses only exist while Oncer works: `PENDING` (the intent is
recorded) and `IN_FLIGHT` (the call is running).

`UNKNOWN` is never treated as a failure. Only a probe or a person moves an action
out of it. When neither a probe nor the system can settle it, the result has
`needs_human` set, and the agent is told it needs a person to check. A person
settles it with `oncer resolve` (or `oncer.resolve()` in code):

```python
--8<-- "snippets/resolve.py"
```

`committed=False` marks it `FAILED`, so the next run may try again.

### Which errors are failures

Oncer can't know whether an exception means "the system rejected this" or "we
don't know what happened", so **an unclassified exception makes the action
`UNKNOWN`**, never `FAILED`. That's the safe default, but a plain validation error
(a malformed phone, a 422) would then block retries until a person looks. Tell
Oncer which errors are definite rejections, by raising `oncer.DefinitiveFailure`
or with `classify_error`:

```python
--8<-- "snippets/errors.py"
```

`oncer.classify_http_status(code)` gives the usual answer for HTTP: 4xx are
definite, except 408, 409 and 429; 5xx are unknown. A `FAILED` action can be
called again, including with a corrected payload.

## Action keys

Each action's ID comes from its type and the business keys you declare (an
email, an order number), never from anything a model wrote. The same intent
always gets the same ID, across retries, restarts, workers and agents. So a
repeat finds the existing ledger row instead of calling the system again. See
[Choosing a key](keys.md).

## The ledger

Before every call, Oncer writes the intent to its ledger (SQLite by default,
Postgres for several machines). A crash at any point leaves a record that the
next run can recover. The ledger also keeps an event log per action:
`oncer timeline <action_id>` shows it.

What's stored is redacted first: declared `sensitive_fields`, anything whose name
looks like a secret (password, token, API key, cookie...), and values that look
like secrets (bearer tokens, JWTs, common API key formats). The original payload
is stored only with `store_payload=True`; by default only its hash is kept, so a
repeat with a different payload is still caught (`PayloadConflictError`).

## Probes

A probe answers one question: did this write happen? It searches the real system
by the action's business keys and returns one of:

- `ProbeResult.found(external_ref)`: exactly one matching record.
- `ProbeResult.not_found()`: nothing there. Nothing was saved, so Oncer
  retries (up to `auto_retry_after_not_found`), then reports `FAILED`.
- `ProbeResult.ambiguous(evidence)`: can't tell (two matches, say); a person
  decides.

Oncer runs the probe before the first call (so a write made by an earlier,
forgotten run isn't repeated) and after any unclear outcome. After an unclear
outcome it first waits `visibility_delay` seconds after the call ends (default 5),
because many systems take a moment to show a new record in search. Only a
`not_found` after that wait allows a retry, up to `auto_retry_after_not_found`
more attempts (default 2).

The probe is optional. Without one, keys still stop repeats and races, but an
unclear outcome can't be checked automatically: the action stays `UNKNOWN` and
needs a person. See [Writing a probe](writing-a-probe.md).

## Leases and fencing

Each run holds a lease on its action, renewed in the background, so two workers
never run the same action at once. A second caller is told the action is in
progress (`UNKNOWN`, "do not retry").

When several actions share something that can only do one thing at a time, such
as one browser session per login, declare it with `lease_keys`:

```python
--8<-- "snippets/leases.py"
```

If the shared resource stays busy past `lease_wait`, the result is `FAILED` with
`reason="busy"` and `retryable=True`: nothing was done, and calling again is safe.
Only a hash of each lease key is stored.

If a worker dies mid-call, its lease expires and the action becomes `UNKNOWN`;
the next run probes it instead of repeating it (`oncer recover` does this on
demand). If a worker only stalls and wakes after another has taken over, its late
write is refused (fencing): every status change checks, in the same transaction,
that the writer still holds the lease. The stalled worker's outcome is kept as
evidence, and the probe confirms what happened.

## Storage

SQLite suits one machine. When workers run on several machines, use Postgres:
`pip install 'oncer[postgres]'` and set `ONCER_STORE` to a `postgresql://` URL.
Oncer creates its tables on first use, and lease expiry follows the database's
clock. Behind a transaction-mode pooler (PgBouncer, Supabase, Neon), add
`?prepared_statements=false` to the URL.
