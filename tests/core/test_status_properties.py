from hypothesis import given
from hypothesis import strategies as st

from oncer.core.errors import IllegalTransitionError
from oncer.core.status import Status, Trigger, next_status

LEAVES_UNKNOWN = {
    Trigger.PROBE_FOUND,
    Trigger.PROBE_NOT_FOUND,
    Trigger.HUMAN_COMMITTED,
    Trigger.HUMAN_FAILED,
}

trigger_sequences = st.lists(st.sampled_from(list(Trigger)), max_size=60)


def run(triggers: list[Trigger]) -> list[tuple[Status, Trigger, Status]]:
    """Apply triggers from PENDING, skipping illegal ones; return the steps taken."""
    steps = []
    status = Status.PENDING
    for trigger in triggers:
        try:
            target = next_status(status, trigger)
        except IllegalTransitionError:
            continue
        steps.append((status, trigger, target))
        status = target
    return steps


@given(trigger_sequences)
def test_status_is_always_a_known_status(triggers: list[Trigger]) -> None:
    for _, _, target in run(triggers):
        assert target in Status


@given(trigger_sequences)
def test_committed_is_never_left(triggers: list[Trigger]) -> None:
    for source, _, _ in run(triggers):
        assert source is not Status.COMMITTED


@given(trigger_sequences)
def test_only_probes_or_humans_leave_unknown(triggers: list[Trigger]) -> None:
    for source, trigger, target in run(triggers):
        if source is Status.UNKNOWN and target is not Status.UNKNOWN:
            assert trigger in LEAVES_UNKNOWN


@given(trigger_sequences)
def test_execution_starts_only_from_pending_or_failed(triggers: list[Trigger]) -> None:
    for source, _, target in run(triggers):
        if target is Status.IN_FLIGHT:
            assert source in {Status.PENDING, Status.FAILED}


@given(st.sampled_from(list(Status)), st.sampled_from(list(Trigger)))
def test_illegal_steps_raise_and_legal_steps_return_a_status(
    current: Status, trigger: Trigger
) -> None:
    try:
        target = next_status(current, trigger)
    except IllegalTransitionError:
        return
    assert target in Status
