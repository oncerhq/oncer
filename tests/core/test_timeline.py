"""Readable timelines from stored events."""

from datetime import UTC, datetime, timedelta

from oncer.core.models import ActionEvent, EventType, UnknownEventType
from oncer.core.timeline import format_timeline

START = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)


def event(
    kind: EventType | UnknownEventType, data: object, seconds: float = 0.0
) -> ActionEvent:
    return ActionEvent(
        id=1,
        action_id="act_1",
        at=START + timedelta(seconds=seconds),
        type=kind,
        data=data,
    )


def test_no_events_no_lines() -> None:
    assert format_timeline([]) == []


def test_each_event_gets_one_readable_line() -> None:
    lines = format_timeline(
        [
            event(
                EventType.INTENT_RECORDED, {"action_type": "crm.x", "mode": "enforce"}
            ),
            event(
                EventType.LEASE_ACQUIRED,
                {"owner": "o", "expires_at": "t", "shared_keys": []},
            ),
            event(EventType.STATUS_CHANGED, {"from": "PENDING", "to": "IN_FLIGHT"}),
            event(EventType.ATTEMPT_STARTED, {"attempt": 1}),
            event(
                EventType.ATTEMPT_ERRORED,
                {
                    "error_type": "TimeoutError",
                    "message": "TimeoutError: slow",
                    "classification": "ambiguous",
                },
                0.5,
            ),
            event(EventType.ATTEMPT_ERRORED, {"error_type": "ValueError"}, 0.5),
            event(
                EventType.PROBE_RUN,
                {"kind": "found", "external_ref": "c_1", "evidence": {"matches": 1}},
                2.25,
            ),
            event(
                EventType.GUARD_CHECKED,
                {"kind": "not_found", "external_ref": None, "evidence": None},
            ),
            event(
                EventType.PROBE_RUN,
                {"error_type": "ConnectionError", "message": "ConnectionError: down"},
            ),
            event(EventType.NEEDS_HUMAN, {"reason": "no probe declared"}),
            event(
                EventType.HUMAN_RESOLVED,
                {"by": "jay", "outcome": "committed", "note": "checked"},
            ),
            event(
                EventType.HUMAN_RESOLVED,
                {"by": "jay", "outcome": "failed", "note": None},
            ),
            event(EventType.ATTEMPT_SUCCEEDED, {"attempt": 2}),
            event(EventType.RESOURCE_BUSY, {"waited_seconds": 10}),
            event(UnknownEventType(name="from_the_future"), ["x"]),
            event(EventType.LEASE_RELEASED, None, 12.5),
        ]
    )
    details = [
        line.split(maxsplit=2)[2] if len(line.split()) > 2 else "" for line in lines
    ]
    assert details == [
        "crm.x (enforce mode)",
        "",
        "PENDING -> IN_FLIGHT",
        "attempt 1",
        "TimeoutError: slow (ambiguous)",
        "ValueError",
        'found, ref c_1, evidence {"matches": 1}',
        "not_found",
        "probe error: ConnectionError: down",
        "no probe declared",
        "committed by jay: checked",
        "failed by jay",
        "attempt 2",
        '{"waited_seconds": 10}',
        '["x"]',
        "",
    ]
    assert lines[0].startswith("  +0.00s  intent_recorded ")
    assert lines[6].startswith("  +2.25s  probe_run ")
    assert lines[-1] == " +12.50s  lease_released"
    assert lines[14].split()[1] == "from_the_future"
