# Writing a probe

A probe tells Oncer whether a write happened. It receives the same arguments as
the action (plus `ctx`, if it declares a `ctx` parameter), searches the real
system by the business key, and returns:

| It finds | Return | Oncer then |
|:---|:---|:---|
| Exactly one match | `ProbeResult.found(external_ref)` | `COMMITTED`, no new call |
| Nothing | `ProbeResult.not_found()` | Nothing was saved: retried (up to `auto_retry_after_not_found`), then `FAILED` |
| Two or more, or can't tell | `ProbeResult.ambiguous(evidence)` | `UNKNOWN`, a person decides |

A probe that raises is not an answer: Oncer logs a warning, leaves the action
`UNKNOWN` and probes again on the next run.

## The visibility delay

Many systems show a new record in search a moment after saving it: search
indexes, read replicas, caches, batch jobs. A probe that runs too early sees
nothing and says `not_found` for a write that happened, and the retry creates
the duplicate Oncer exists to stop.

So after an unclear outcome, Oncer waits `visibility_delay` seconds after the call
ends (the write may land at any moment while it runs) before trusting `not_found`. The default is 5 seconds. Set it to
at least the longest delay you see in the real system. If you don't know it, run
[shadow mode](shadow-mode.md) first to check whether your wait is long enough
(its timelines [bound the delay](shadow-mode.md#bounding-the-visibility-delay)),
or time it by hand: save a record, then search until it appears. The [benchmark](benchmark.md) shows what a
wait that's too short does.

The wait only applies to unclear outcomes. A call that succeeds or fails clearly
isn't slowed down.

## An API probe

Search by the business key and count the matches. This one runs against the
bundled demo CRM (`uv run python -m apps.demo_crm` in a checkout), whose first
save of the run loses its response:

```python
--8<-- "snippets/probe_api.py"
```

Points that matter in your own probe:

- **Match on the same fields as the key.** The search here is by email, but only
  records with the same name count, because the key is email + name.
- **Two matches are `ambiguous`, not `found`.** Oncer can't tell which one is
  this action's; a person should.
- **Let a failed search raise.** A 500 from the search endpoint means "I don't
  know", which is not `not_found`.
- **Errors from the write:** say which ones are definite rejections
  (`classify_error`); everything else is `UNKNOWN`.

## A browser probe

For systems with no API, `oncer[browser]` drives a web form with Playwright and
checks the result by searching the UI. `search_probe` opens its own tab in the
same logged-in session (the action's tab may be mid-navigation after a timeout),
counts the result rows and closes the tab:

```python
--8<-- "snippets/probe_browser.py"
```

`submit_form` treats anything failing before the submit click as a definite
`FAILED`: nothing was sent. From the moment the click is attempted, anything other
than the `confirmed` or `rejected` element appearing within `step_timeout` makes
the action `UNKNOWN`, and the probe settles it. The `lease_keys` line keeps two
actions from using the one logged-in session at once.

## Testing your probe

- Create a record, then probe: `found`, with the right `external_ref`.
- Probe a key that doesn't exist: `not_found`.
- Create two records with the same key: `ambiguous`.
- Time how long a new record takes to appear in search, and set
  `visibility_delay` above it.

Both examples above run in Oncer's test suite, against a fresh demo CRM.
