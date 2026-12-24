"""Readable timelines from stored events."""

from datetime import UTC, datetime, timedelta

from oncer.core.models import ActionEvent, EventType, UnknownEventType
from oncer.core.timeline import describe_event, format_timeline

START = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)


def event(
    kind: EventType | UnknownEventType, data: object, seconds: float = 0.0
) -> ActionEvent:
    return ActionEvent.model_validate(
        {
            "id": 1,
            "action_id": "act_1",
            "at": START + timedelta(seconds=seconds),
            "type": kind,
            "data": data,
        }
    )


def test_no_events_no_lines() -> None:
    assert format_timeline([]) == []


def test_lines_show_elapsed_time_and_a_sentence() -> None:
    lines = format_timeline(
        [
            event(EventType.ATTEMPT_STARTED, {"attempt": 1}),
            event(EventType.PROBE_RUN, {"kind": "found", "external_ref": "c_1"}, 2.25),
            event(EventType.LEASE_RELEASED, {"owner": "w1"}, 12.5),
        ]
    )
    assert lines == [
        "  +0.00s  Attempt 1 started",
        "  +2.25s  Probe: found the record (ref c_1)",
        " +12.50s  Lease released by worker w1",
    ]


CASES: list[tuple[str, object, str]] = [
    (
        "intent_recorded",
        {"action_type": "crm.x", "mode": "shadow"},
        "Intent recorded: crm.x",
    ),
    (
        "status_changed",
        {"from": "PENDING", "to": "IN_FLIGHT"},
        "Status PENDING -> IN_FLIGHT",
    ),
    (
        "status_changed",
        {"from": "IN_FLIGHT", "to": "UNKNOWN", "reason": "lease_expired"},
        "Status IN_FLIGHT -> UNKNOWN (lease expired)",
    ),
    ("attempt_succeeded", {"attempt": 2}, "Attempt 2 succeeded"),
    (
        "attempt_errored",
        {
            "attempt": 1,
            "error_type": "TimeoutError",
            "message": "TimeoutError: slow",
            "classification": "ambiguous",
        },
        "Attempt 1 errored: TimeoutError: slow (outcome unclear)",
    ),
    (
        "attempt_errored",
        {
            "attempt": 1,
            "error_type": "ReadTimeout",
            "message": "ReadTimeout",
            "classification": "ambiguous",
        },
        "Attempt 1 errored: ReadTimeout (outcome unclear)",
    ),
    (
        # As older ledgers stored an error with an empty message.
        "attempt_errored",
        {
            "attempt": 1,
            "error_type": "ReadTimeout",
            "message": "ReadTimeout: ",
            "classification": "ambiguous",
        },
        "Attempt 1 errored: ReadTimeout (outcome unclear)",
    ),
    (
        "attempt_errored",
        {"attempt": 1, "error_type": "ValueError", "classification": "definitive"},
        "Attempt 1 errored: ValueError (rejected)",
    ),
    (
        "guard_checked",
        {"kind": "not_found", "external_ref": None, "evidence": None},
        "Checked before acting: found nothing",
    ),
    (
        "probe_run",
        {"kind": "ambiguous", "evidence": {"matches": 2}, "source": "shadow-report"},
        'Probe: found more than one match (evidence {"matches": 2}) [shadow-report]',
    ),
    (
        "probe_run",
        {"error_type": "ConnectionError", "message": "ConnectionError: down"},
        "Probe raised an error: ConnectionError: down",
    ),
    (
        "probe_run",
        {"error_type": "ReadTimeout", "message": "ReadTimeout: "},
        "Probe raised an error: ReadTimeout",
    ),
    (
        "lease_acquired",
        {"owner": "w1", "expires_at": "t", "shared_keys": ["h1", "h2"]},
        "Lease taken by worker w1 (and 2 shared resources)",
    ),
    (
        "lease_acquired",
        {"owner": "w1", "expires_at": "t", "shared_keys": []},
        "Lease taken by worker w1",
    ),
    (
        "lease_lost",
        {"outcome": "succeeded"},
        "Lease lost: another worker took over, so this worker's late outcome"
        " (succeeded) was kept as evidence only",
    ),
    (
        "resource_busy",
        {"shared_keys": ["h"], "waited_seconds": 10.0},
        "A shared resource stayed busy for 10.0s; nothing ran",
    ),
    (
        "human_resolved",
        {"by": "jay", "outcome": "committed", "note": "checked"},
        'Resolved by jay as committed: "checked"',
    ),
    (
        "human_resolved",
        {"by": "jay", "outcome": "failed", "note": None},
        "Resolved by jay as failed",
    ),
    (
        "needs_human",
        {"reason": "no probe declared"},
        "Needs a person: no probe declared",
    ),
    (
        "attempt_errored",
        {"error_type": "OSError", "message": "OSError: x"},
        "Attempt errored: OSError: x",
    ),
    (
        "shadow_finding",
        {"finding": "would_block_duplicate"},
        "Shadow: would have blocked this call: the action already succeeded",
    ),
    ("shadow_finding", {"finding": "new_kind"}, "Shadow: new kind"),
    ("payload_replaced", {"old_payload_hash": "a"}, "Payload replaced before a retry"),
    ("from_the_future", ["x"], 'from_the_future: ["x"]'),
    ("from_the_future", None, "from_the_future"),
]


def test_every_event_type_reads_as_a_sentence() -> None:
    for kind, data, expected in CASES:
        assert describe_event(kind, data) == expected, kind


def test_unknown_types_load_and_show() -> None:
    line = format_timeline([event(UnknownEventType(name="later"), {"a": 1})])
    assert line == ['  +0.00s  later: {"a": 1}']
