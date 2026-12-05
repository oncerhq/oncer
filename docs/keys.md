# Choosing a key and normalization

The key is what makes two calls "the same write". Oncer derives the action ID from
the action's `type`, the business keys you declare, and an optional time bucket.
Nothing else goes in: not the model's tool-call ID, not a request ID, not text the
model wrote, since those change on every retry.

## Pick what the business would call a duplicate

Ask: if this ran twice, which fields would make a person say "that's the same
thing twice"?

| Write | A good key | Why |
|:---|:---|:---|
| Create a contact | `email` | One contact per email. |
| Create an opportunity | `email` + `name` | Several deals per contact, but not the same deal twice. |
| Submit a claim | `claim_id` | The claim already has an ID in your system. |
| Book an appointment | `patient_id` + `slot` | One booking per patient per slot. |
| Send a reminder | `customer_id` + `time_bucket="day"` | Once per day, not once ever. |

Too narrow (`email` alone for opportunities) blocks a real second deal; too wide
(adding a free-text `notes` field) lets a reworded repeat through. Keys must be
non-blank strings, integers or booleans: a missing value is an error, not a
shared ID.

## Normalize, so spellings agree

Oncer never changes key values. A model may send `Ana@Example.com ` once and
`ana@example.com` the next time, and that would be two different IDs. Normalize
before Oncer sees them. The cleanest place is the input model, because Oncer also
compares the whole payload: the same key with a different payload is refused
(`PayloadConflictError`), never merged.

```python
--8<-- "snippets/keys.py"
```

Rules of thumb: lowercase emails; trim and collapse spaces in names; strip
formatting from phone numbers; never normalize a value whose case matters (some
IDs are case-sensitive).

The MCP proxy does this in its config instead: `normalize = { email = "lower",
name = "casefold-strip" }` normalizes the key arguments for the ID, the payload
check and probe matching, while the server still receives what the model sent.
See the [MCP proxy reference](mcp-proxy.md).

## Time buckets

`time_bucket="hour"` or `"day"` (UTC), or a function of the time, adds a period to
the ID. The same keys at 23:59 and 00:00 then give two IDs, by design: use a
bucket only when "once per period" is what you want.

## Changing a key later

The ID depends on the type and the key, so changing either gives new IDs: actions
recorded under the old ones won't match. Change keys between deployments, not
while actions are in flight, and keep `type` stable.
