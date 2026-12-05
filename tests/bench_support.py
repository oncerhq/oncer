"""Settings shared by the tests that run the benchmark on the real clock."""

# Every timeout, delay and wait is this many times the published one, so a stalled
# CI runner can't change an outcome. The outcomes match the published scale of 1.
TIME_SCALE = 4.0
