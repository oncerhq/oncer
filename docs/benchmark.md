# Benchmark

The benchmark compares three ways of making the same create call against the
bundled demo CRM, a small "legacy" system that accepts duplicates:

- **Naive retry:** the usual loop. Up to 3 attempts, retrying timeouts, lost
  connections and 5xx responses, and trusting any 2xx.
- **Check then retry:** the same loop, plus a search of the CRM by email (the key
  Oncer's probe uses) straight after each timeout, lost connection or 5xx. If the
  record is there, it stops and reports success; if not, it retries. It keeps no
  ledger and doesn't wait for search to catch up with saves. Where the job may
  already have run (the repeated call, the race, and the restart after a crash),
  it also searches before calling, as check-first code does.
- **Oncer:** the same call wrapped by Oncer, with a probe that searches the CRM by
  email. Oncer's defaults: up to 3 attempts, retrying only after the probe confirms
  nothing was saved.

It counts what actually exists in the CRM after each run, not what each runner
believes happened.

## Results

**With plain retries, 98% of faults after a save became duplicates (85 of 87).
Checking first still duplicated 88% of the time when search lagged (14 of 16),
and created 178–263 duplicates when five agents raced. Oncer created none.**
In total, naive retries created 601 duplicates, check-then-retry 192–277 and
Oncer 0. 8 scenarios × 100 runs, 20% of calls faulted. Naive retries also
made 2 wrong reports; check-then-retry and Oncer made none, and Oncer flagged no
outcome for a person.

The CRM is simulated, with injected faults, so the result is reproducible.
Real-world numbers come from shadow mode on your own system.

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

The race has no injected faults, so check-then-retry's count there depends on
timing: 178–263 is the range over five runs with seed 1 on the same commit. Every
other number was the same in all five runs.

Where search shows a new record at once, check-then-retry created no duplicates.
It searches straight after a failure and keeps no record of calls in progress, so
it misses a record that search hasn't shown yet, and agents that check at the same
moment can all find nothing and all create.

"Lost" means the run ended with no record. In the one lost run, all three attempts
were lost before the CRM saved anything; Oncer reported it to the agent as
`FAILED`, after its probe confirmed nothing was there.

Seed 1, API driver, Python 3.11.18 on macOS, `uv run python -m apps.bench`.

## What happens if Oncer is misconfigured

The same system twice: a lost response after the save, and new records that show
up in search only after a delay (4 seconds). Only Oncer's search wait
(`visibility_delay`) changes. Both rows meet the same faults. Check-then-retry
searches straight away in both, so it misses the record in both.

| Setup | Naive: duplicates / lost | Check then retry: duplicates / lost | Oncer: duplicates / lost / flagged for a human |
|:---|---:|---:|---:|
| Search wait longer than the system's delay (4.5s) | 16 / 0 | 16 / 0 | 0 / 0 / 0 |
| Misconfigured: search wait shorter than the system's delay (0.5s) | 16 / 0 | 16 / 0 | 16 / 0 / 0 |

A probe can't see a record before the system shows it, so set `visibility_delay`
to at least the system's delay, or run [shadow mode](shadow-mode.md) first to
check whether your wait is long enough.

With the short wait, every probe misses a record that exists: Oncer retries,
creating duplicates, and if all three attempts time out it reports `FAILED` for a
write that happened. These two rows are left out of the headline numbers.

## Duplicate rates

For each scenario with injected faults: duplicates, out of the faults that saved a
record before the call failed (so a retry could duplicate it). A request lost
before the save can't cause a duplicate, so that row has no rate. Each runner
makes its own number of calls, so each meets its own number of such faults.

| Scenario | Naive retry | Check then retry | Oncer |
|:---|---:|---:|---:|
| Response lost after save | 24 of 24 (100%) | 0 of 22 (0%) | 0 of 22 (0%) |
| Error returned after save | 22 of 23 (96%) | 0 of 18 (0%) | 0 of 18 (0%) |
| Save slower than timeout | 30 of 31 (97%) | 0 of 25 (0%) | 0 of 25 (0%) |
| Request lost before save | — | — | — |
| Crash mid-call, then restart | 9 of 9 (100%) | 0 of 9 (0%) | 0 of 9 (0%) |
| Search lags behind saves | 16 of 16 (100%) | 14 of 16 (88%) | 0 of 14 (0%) |
| Search wait longer than the system's delay | 16 of 16 (100%) | 16 of 16 (100%) | 0 of 13 (0%) |
| Misconfigured: search wait shorter than the system's delay | 16 of 16 (100%) | 16 of 16 (100%) | 16 of 16 (100%) |

## Reproduce it

```bash
git clone https://github.com/oncerhq/oncer && cd oncer
uv sync --all-extras
uv run oncer bench                       # JSON API, about a minute
uv run oncer bench --browser             # the UI with Playwright (needs Chromium)
uv run oncer bench --seed 2 --fault-rate 0.5 --runs 200
```

`oncer bench` runs `python -m apps.bench` from a checkout; the benchmark and the
demo CRM aren't part of the installed package.

Everything runs locally: the CRM starts on a free localhost port. Each scenario
runs 100 times (20 with `--browser`). In the fault scenarios, each create call,
retries included, gets the scenario's fault with probability 20%
(`--fault-rate`). A seeded plan shared by all three runners decides which calls,
so the same `--seed` gives the same table, apart from check-then-retry's race
row, which depends on timing. Output goes to `bench-results/`: `results.md` (the
tables) and `results.json` (every run, the settings, versions and git commit).

The benchmark uses the real clock. The client waits 0.5s for the CRM (2s with
`--browser`) only on calls that carry an injected timing fault: response lost
after save, save slower than timeout, or request lost before save. Every other
call waits 5s, so a busy machine doesn't add timeouts nobody chose. If such a call
times out anyway, the output starts with a warning naming the rows, and the
numbers shouldn't be published. The scenarios' delays are set so that no probe
lands near the moment a record turns visible; a test checks this.

## Scenarios

- **Agent repeats the call after success:** no faults; the agent calls the tool
  again after it succeeded, as LLM agents often do.
- **5 agents race on one action:** no faults; five agents make the same call at
  the same moment. The Oncer agents that lost the race were told "in progress"
  (`UNKNOWN`), or `COMMITTED` if the winner had already finished; none created a
  record.
- **Response lost after save:** the CRM saves, then never answers; the client
  times out.
- **Error returned after save:** the CRM saves, then answers 500.
- **Save slower than timeout:** the CRM saves at once, but answers after the
  client's timeout. The write has landed before Oncer probes, so this isn't a
  late commit (see [Limits](limits-faq.md)).
- **Request lost before save:** nothing is saved, and the client times out.
- **Crash mid-call, then restart:** the worker process is killed either before it
  sends the request or after the save, then the job runs again.
- **Search lags behind saves:** a response lost after save, and new records show
  up in search 1s after saving; Oncer waits 1.5s.
- **The misconfiguration pair:** described above.

## Full table

| Scenario | Runner | Faults | Effects | Duplicates | Lost | Wrong reports | Resolved by probe | Left UNKNOWN |
|:---|:---|---:|---:|---:|---:|---:|---:|---:|
| Agent repeats the call after success | Naive retry | 0 | 200 | 100 | 0 | 0 | — | — |
| Agent repeats the call after success | Check then retry | 0 | 100 | 0 | 0 | 0 | — | — |
| Agent repeats the call after success | Oncer | 0 | 100 | 0 | 0 | 0 | 0 | 0 |
| 5 agents race on one action | Naive retry | 0 | 500 | 400 | 0 | 0 | — | — |
| 5 agents race on one action | Check then retry | 0 | 278–363 | 178–263 | 0 | 0 | — | — |
| 5 agents race on one action | Oncer | 0 | 100 | 0 | 0 | 0 | 0 | 0 |
| Response lost after save | Naive retry | 24 | 124 | 24 | 0 | 0 | — | — |
| Response lost after save | Check then retry | 22 | 100 | 0 | 0 | 0 | — | — |
| Response lost after save | Oncer | 22 | 100 | 0 | 0 | 0 | 22 | 0 |
| Error returned after save | Naive retry | 23 | 122 | 22 | 0 | 1 | — | — |
| Error returned after save | Check then retry | 18 | 100 | 0 | 0 | 0 | — | — |
| Error returned after save | Oncer | 18 | 100 | 0 | 0 | 0 | 18 | 0 |
| Save slower than timeout | Naive retry | 31 | 130 | 30 | 0 | 1 | — | — |
| Save slower than timeout | Check then retry | 25 | 100 | 0 | 0 | 0 | — | — |
| Save slower than timeout | Oncer | 25 | 100 | 0 | 0 | 0 | 25 | 0 |
| Request lost before save | Naive retry | 34 | 99 | 0 | 1 | 0 | — | — |
| Request lost before save | Check then retry | 34 | 99 | 0 | 1 | 0 | — | — |
| Request lost before save | Oncer | 34 | 99 | 0 | 1 | 0 | 24 | 0 |
| Crash mid-call, then restart | Naive retry | 17 | 109 | 9 | 0 | 0 | — | — |
| Crash mid-call, then restart | Check then retry | 17 | 100 | 0 | 0 | 0 | — | — |
| Crash mid-call, then restart | Oncer | 17 | 100 | 0 | 0 | 0 | 17 | 0 |
| Search lags behind saves | Naive retry | 16 | 116 | 16 | 0 | 0 | — | — |
| Search lags behind saves | Check then retry | 16 | 114 | 14 | 0 | 0 | — | — |
| Search lags behind saves | Oncer | 14 | 100 | 0 | 0 | 0 | 14 | 0 |
| Search wait longer than the system's delay | Naive retry | 16 | 116 | 16 | 0 | 0 | — | — |
| Search wait longer than the system's delay | Check then retry | 16 | 116 | 16 | 0 | 0 | — | — |
| Search wait longer than the system's delay | Oncer | 13 | 100 | 0 | 0 | 0 | 13 | 0 |
| Misconfigured: search wait shorter than the system's delay | Naive retry | 16 | 116 | 16 | 0 | 0 | — | — |
| Misconfigured: search wait shorter than the system's delay | Check then retry | 16 | 116 | 16 | 0 | 0 | — | — |
| Misconfigured: search wait shorter than the system's delay | Oncer | 16 | 116 | 16 | 0 | 0 | 13 | 0 |

The check-then-retry race row is the range over five runs with seed 1; every other
number was the same in all five. The check-then-retry and Oncer rows can show
fewer faults than the naive rows: they make fewer calls (neither retries once a
search finds the record), so fewer calls draw a fault.

- **Faults**: faults injected (or crashes, in the crash row).
- **Effects**: records created in the CRM; the ideal is one per run.
- **Duplicates**: records beyond the first, over all runs.
- **Lost**: runs that ended with no record, whatever the agent was told.
- **Wrong reports**: runs reported as success with no record, or as failed with
  one; "unknown" is never counted as wrong.
- **Resolved by probe**: runs that went `UNKNOWN` and were settled automatically.
- **Left UNKNOWN**: runs Oncer could not settle: they are waiting for a person.
