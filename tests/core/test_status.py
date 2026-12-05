import itertools

import pytest

from oncer.core.errors import IllegalTransitionError
from oncer.core.status import (
    ALLOWED_EDGES,
    Status,
    Trigger,
    ensure_edge_allowed,
    next_status,
    statuses_accepting,
)

S = Status
T = Trigger

# Every allowed (status, trigger) -> status edge, written out independently of
# status.py; anything not listed must raise IllegalTransitionError.
EXPECTED = {
    (S.PENDING, T.EXECUTE_STARTED): S.IN_FLIGHT,
    (S.PENDING, T.GUARD_FOUND): S.COMMITTED,
    (S.PENDING, T.GUARD_AMBIGUOUS): S.UNKNOWN,
    (S.IN_FLIGHT, T.RESPONSE_SUCCEEDED): S.COMMITTED,
    (S.IN_FLIGHT, T.RESPONSE_FAILED): S.FAILED,
    (S.IN_FLIGHT, T.RESPONSE_UNCLEAR): S.UNKNOWN,
    (S.IN_FLIGHT, T.LEASE_EXPIRED): S.UNKNOWN,
    (S.UNKNOWN, T.PROBE_FOUND): S.COMMITTED,
    (S.UNKNOWN, T.HUMAN_COMMITTED): S.COMMITTED,
    (S.UNKNOWN, T.PROBE_NOT_FOUND): S.FAILED,
    (S.UNKNOWN, T.HUMAN_FAILED): S.FAILED,
    (S.UNKNOWN, T.PROBE_AMBIGUOUS): S.UNKNOWN,
    (S.FAILED, T.RETRY_STARTED): S.IN_FLIGHT,
    (S.FAILED, T.GUARD_FOUND): S.COMMITTED,
    (S.FAILED, T.GUARD_AMBIGUOUS): S.UNKNOWN,
}

EVERY_PAIR = list(itertools.product(Status, Trigger))


@pytest.mark.parametrize(("current", "trigger"), EVERY_PAIR)
def test_every_status_and_trigger_pair(current: Status, trigger: Trigger) -> None:
    expected = EXPECTED.get((current, trigger))
    if expected is None:
        with pytest.raises(IllegalTransitionError):
            next_status(current, trigger)
    else:
        assert next_status(current, trigger) is expected


def test_committed_is_terminal() -> None:
    assert not any(source is S.COMMITTED for source, _ in ALLOWED_EDGES)


@pytest.mark.parametrize(("source", "target"), list(itertools.product(Status, Status)))
def test_edges_match_the_trigger_table(source: Status, target: Status) -> None:
    allowed = (source, target) in {(s, t) for (s, _), t in EXPECTED.items()}
    if allowed:
        ensure_edge_allowed(source, target)
    else:
        with pytest.raises(IllegalTransitionError):
            ensure_edge_allowed(source, target)


def test_guard_triggers_are_accepted_from_pending_and_failed_only() -> None:
    assert statuses_accepting(T.GUARD_FOUND) == {S.PENDING, S.FAILED}
    assert statuses_accepting(T.GUARD_AMBIGUOUS) == {S.PENDING, S.FAILED}
    assert statuses_accepting(T.PROBE_FOUND) == {S.UNKNOWN}
