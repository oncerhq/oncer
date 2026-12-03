# Oncer

Oncer makes AI agents' actions in other systems happen exactly once and report
honestly. Every action returns `COMMITTED`, `FAILED` or `UNKNOWN`, never a guess.

Status: pre-release. The API may change before 0.1.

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

From plain (non-async) code use `create_contact.run_sync(contact)`, or
`oncer.sync.wrap(function, ...)`.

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

## Storage

Oncer stores its ledger in SQLite by default (`oncer.db` in the working
directory). That suits one machine. When workers run on several machines, use
Postgres:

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

## License

Apache-2.0
