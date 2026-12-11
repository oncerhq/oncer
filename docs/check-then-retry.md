# Why checking first isn't enough

The usual fix for duplicate writes after a timeout is to search before retrying:
"if the record is there, don't create it again". It's the right idea, and it's
what a probe does. Done by hand, it fails in four ways.

**1. Search lags behind saves.** Many systems show a new record in search only
after a delay: an index refresh, a read replica, a cache, a nightly sync. A search
right after a timeout says "not found" for a write that happened, the retry
creates a second record, and both show up a moment later.
`oncer demo --check-then-retry` shows exactly this. Oncer waits
`visibility_delay` after the call ends before it trusts "not found".

**2. Two agents check at the same time.** Both search, both find nothing, both
create. Checking doesn't stop a race; a lease does. Oncer holds one per action, so
only one worker checks and writes at a time, and the others are told it's in
progress.

**3. The check happens in the agent's head.** If the model decides whether to
search, it can skip it, misread the result, or retry in a later turn after the
context that knew about the timeout is gone. Oncer's check runs in code, keyed by
business data, every time, including a week later.

**4. "Not found" and "can't tell" look the same.** A search that errors, or
returns two matching records, isn't a "no". Hand-written retry code usually
treats it as one. Oncer keeps three answers apart: found, not found, and
ambiguous, which goes to a person instead of a retry.

There's also what happens after a crash: a process killed between the save and
the check leaves nothing behind to say a write was in progress. Oncer records the
intent before the call, so the next run knows to check.

`oncer demo --check-then-retry` shows case 1 in a few seconds. The
[benchmark](benchmark.md#results) runs check-then-retry beside naive retries and
Oncer. Where search shows a new record at once, it created no duplicates. When
search lags behind saves, it duplicated 14 of 16 (88%) of the writes that could
have been duplicated, against Oncer's 0 of 14; with five agents racing, it created
178–263 duplicates in 100 runs, depending on timing, against Oncer's 0
([duplicate rates](benchmark.md#duplicate-rates)).
