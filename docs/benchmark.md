# Benchmark

The benchmark compares two ways of making the same create call against the bundled
demo CRM, a small "legacy" system with no idempotency support:

- **Naive retry:** the usual loop. Up to 3 attempts, retrying timeouts, lost
  connections and 5xx responses, and trusting any 2xx.
- **Oncer:** the same call wrapped by Oncer, with a probe that searches the CRM by
  email. Oncer's defaults: up to 3 attempts, retrying only after the probe confirms
  nothing was saved.

It counts what actually exists in the CRM after each run, not what each runner
believes happened.

## Reproduce it

```sh
uv sync --all-extras
uv run python -m apps.bench                # JSON API, about 30s
uv run python -m apps.bench --browser      # the UI with Playwright (needs Chromium)
uv run python -m apps.bench --seed 2 --fault-rate 0.5 --runs 200
```

Everything runs locally: the CRM starts on a free localhost port. Each scenario runs
100 times (20 with `--browser`). In the fault scenarios, each create call, retries
included, gets the scenario's fault with probability 20% (`--fault-rate`). A seeded
plan shared by both runners decides which calls, so the same `--seed` gives the same
table. Output goes to `bench-results/`: `results.md` (the tables below) and
`results.json` (every run, the settings, versions and git commit).

The client waits 0.5s for the CRM (2s with `--browser`) only on the calls that carry
an injected timing fault: response lost after save, save slower than timeout, or
request lost before save. Every other call, in every scenario, waits 5s, so a busy
machine doesn't add timeouts nobody chose. If such a call times out anyway, the
output starts with a warning naming the rows, and the numbers shouldn't be
published.

## Scenarios

- **Agent repeats the call after success:** no faults; the agent calls the tool
  again after it succeeded, as LLM agents often do.
- **5 agents race on one action:** no faults; five agents make the same call at the
  same moment.
- **Response lost after save:** the CRM saves, then never answers; the client times
  out.
- **Error returned after save:** the CRM saves, then answers 500.
- **Save slower than timeout:** the CRM saves, but answers after the client's timeout.
- **Request lost before save:** nothing is saved, and the client times out.
- **Crash mid-call, then restart:** the worker process is killed either before it
  sends the request or after the save, then the job runs again.
- **Search lags behind saves:** a response lost after save, and new records show up
  in search only after a delay; Oncer's wait is set longer than that delay.
- **Misconfigured: search wait shorter than the system's delay:** the same, with
  Oncer's wait set too short, so a probe can miss a record that exists. It is left
  out of the summary line and shows that the guarantee depends on configuration.

## Results

`uv run python -m apps.bench` (seed 1, API driver, Python 3.9.6):

Across 8 scenarios × 100 runs (20% of calls faulted, excluding the misconfigured-wait row): naive retries created 601 duplicates, 1 lost action and 2 wrong reports; Oncer created 0 duplicates, 1 lost action and 0 wrong reports, and flagged 0 outcomes for a human.

| Scenario | Runner | Faults | Effects | Duplicates | Lost | Wrong reports | Resolved by probe | Left UNKNOWN |
|:---|:---|---:|---:|---:|---:|---:|---:|---:|
| Agent repeats the call after success | Naive retry | 0 | 200 | 100 | 0 | 0 | — | — |
| Agent repeats the call after success | Oncer | 0 | 100 | 0 | 0 | 0 | 0 | 0 |
| 5 agents race on one action | Naive retry | 0 | 500 | 400 | 0 | 0 | — | — |
| 5 agents race on one action | Oncer | 0 | 100 | 0 | 0 | 0 | 0 | 0 |
| Response lost after save | Naive retry | 24 | 124 | 24 | 0 | 0 | — | — |
| Response lost after save | Oncer | 22 | 100 | 0 | 0 | 0 | 22 | 0 |
| Error returned after save | Naive retry | 23 | 122 | 22 | 0 | 1 | — | — |
| Error returned after save | Oncer | 18 | 100 | 0 | 0 | 0 | 18 | 0 |
| Save slower than timeout | Naive retry | 31 | 130 | 30 | 0 | 1 | — | — |
| Save slower than timeout | Oncer | 25 | 100 | 0 | 0 | 0 | 25 | 0 |
| Request lost before save | Naive retry | 34 | 99 | 0 | 1 | 0 | — | — |
| Request lost before save | Oncer | 34 | 99 | 0 | 1 | 0 | 24 | 0 |
| Crash mid-call, then restart | Naive retry | 17 | 109 | 9 | 0 | 0 | — | — |
| Crash mid-call, then restart | Oncer | 17 | 100 | 0 | 0 | 0 | 17 | 0 |
| Search lags behind saves | Naive retry | 16 | 116 | 16 | 0 | 0 | — | — |
| Search lags behind saves | Oncer | 14 | 100 | 0 | 0 | 0 | 14 | 0 |
| Misconfigured: search wait shorter than the system's delay | Naive retry | 16 | 116 | 16 | 0 | 0 | — | — |
| Misconfigured: search wait shorter than the system's delay | Oncer | 16 | 116 | 16 | 0 | 0 | 13 | 0 |

On the misconfigured row, Oncer can report FAILED for a write that happened. Its wait (`visibility_delay`) is 0.5s, but the CRM only shows a new record in search 2s after saving it, so every probe misses records that exist: Oncer retries, creating duplicates, and if all three attempts time out, it reports FAILED. Set `visibility_delay` to at least the longest time the system takes to show a new record in search, as the "Search lags behind saves" row does (1.5s wait, 1s delay); then a probe only says "not found" when nothing was saved. This row was re-timed (the CRM's delay went from 2 to 4 client timeouts) so its probes miss by a clear margin; before, a probe could land on the moment a record turned visible, and the row could differ between runs with the same seed.

- 5 agents race on one action: the Oncer agents that lost the race were told "in progress" (UNKNOWN), or COMMITTED if the winner had already finished; none created a record.
- Request lost before save: Oncer reported its 1 lost run to the agent (1 FAILED after the probe found nothing, 0 UNKNOWN). By default Oncer makes up to 3 attempts, retrying only after its probe confirms nothing was saved; the naive loop makes up to 3.
- **Faults**: faults injected (or crashes, in the crash row).
- **Effects**: records created in the CRM; the ideal is one per run.
- **Duplicates**: records beyond the first, over all runs.
- **Lost**: runs that ended with no record, whatever the agent was told.
- **Wrong reports**: runs reported as success with no record, or as failed with one; "unknown" is never counted as wrong.
- **Resolved by probe**: runs that went UNKNOWN and were settled automatically.
- **Left UNKNOWN**: runs Oncer could not settle: they are waiting for a human.
