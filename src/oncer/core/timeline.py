"""An action's event log as plain sentences (the demo and `oncer timeline`)."""

import json
from collections.abc import Callable, Mapping, Sequence

from oncer.core.models import ActionEvent

_FINDINGS = {
    "would_block_duplicate": "would have blocked this call: the action already "
    "succeeded",
    "probe_found_existing": "the probe found the record before the call",
    "probe_ambiguous": "the probe found more than one matching record",
    "would_mark_unknown": "would have marked the outcome UNKNOWN",
    "would_resolve_unknown_instead_of_executing": "would have checked the earlier "
    "unclear outcome instead of calling again",
    "would_report_in_progress": "would have reported the action as already in "
    "progress (another call was running it)",
    "would_wait_for_lease": "would have waited for a busy shared resource",
    "would_raise_payload_conflict": "would have refused: same action, different "
    "payload",
    "guard_probe_failed": "the check before acting raised an error",
}
_CLASSIFICATIONS = {"ambiguous": "outcome unclear", "definitive": "rejected"}


def format_timeline(events: Sequence[ActionEvent]) -> list[str]:
    """One line per event: seconds since the first event, then what happened.

    Event data is already redacted when stored, so the lines are safe to print.
    """
    if not events:
        return []
    start = events[0].at
    lines = []
    for event in events:
        elapsed = f"+{(event.at - start).total_seconds():.2f}s"
        lines.append(f"{elapsed:>8}  {describe_event(event.type_name, event.data)}")
    return lines


def describe_event(kind: str, data: object) -> str:
    """One event as a sentence; unknown types show their name and data."""
    fields = data if isinstance(data, Mapping) else {}
    describe = _DESCRIBERS.get(kind)
    if describe is None:
        return f"{kind}: {_compact(data)}" if data else kind
    return describe(fields)


def _intent(data: Mapping[str, object]) -> str:
    # The mode is in the timeline's header line.
    return f"Intent recorded: {data.get('action_type')}"


def _status(data: Mapping[str, object]) -> str:
    reason = f" ({str(data['reason']).replace('_', ' ')})" if data.get("reason") else ""
    return f"Status {data.get('from')} -> {data.get('to')}{reason}"


def _error_message(data: Mapping[str, object]) -> str:
    error_type = str(data.get("error_type"))
    message = str(data.get("message") or error_type)
    # Older ledgers stored "ReadTimeout: " for an error with an empty message.
    return error_type if message.rstrip() == f"{error_type}:" else message


def _attempt_errored(data: Mapping[str, object]) -> str:
    message = _error_message(data)
    kind = _CLASSIFICATIONS.get(str(data.get("classification")))
    suffix = f" ({kind})" if kind else ""
    return f"{_attempt(data)} errored: {message}{suffix}"


def _probe(data: Mapping[str, object], label: str) -> str:
    source = " [shadow-report]" if data.get("source") == "shadow-report" else ""
    if "error_type" in data:
        return f"{label} raised an error: {_error_message(data)}{source}"
    kind = data.get("kind")
    outcome = {
        "found": "found the record",
        "not_found": "found nothing",
        "ambiguous": "found more than one match",
    }.get(str(kind), str(kind))
    details = []
    if data.get("external_ref") is not None:
        details.append(f"ref {data['external_ref']}")
    if data.get("evidence") is not None:
        details.append(f"evidence {_compact(data['evidence'])}")
    detail = f" ({', '.join(details)})" if details else ""
    return f"{label}: {outcome}{detail}{source}"


def _lease_taken(data: Mapping[str, object]) -> str:
    shared = data.get("shared_keys")
    count = len(shared) if isinstance(shared, list) else 0
    extra = f" (and {count} shared resource{'s' * (count != 1)})" if count else ""
    return f"Lease taken by worker {data.get('owner')}{extra}"


def _lease_lost(data: Mapping[str, object]) -> str:
    return (
        f"Lease lost: another worker took over, so this worker's late outcome"
        f" ({data.get('outcome')}) was kept as evidence only"
    )


def _busy(data: Mapping[str, object]) -> str:
    return (
        f"A shared resource stayed busy for {data.get('waited_seconds')}s; nothing ran"
    )


def _resolved(data: Mapping[str, object]) -> str:
    note = f': "{data["note"]}"' if data.get("note") else ""
    ref = f" (record {data['external_ref']})" if data.get("external_ref") else ""
    return f"Resolved by {data.get('by')} as {data.get('outcome')}{ref}{note}"


def _finding(data: Mapping[str, object]) -> str:
    finding = str(data.get("finding"))
    return f"Shadow: {_FINDINGS.get(finding, finding.replace('_', ' '))}"


_DESCRIBERS: dict[str, Callable[[Mapping[str, object]], str]] = {
    "intent_recorded": _intent,
    "status_changed": _status,
    "guard_checked": lambda data: _probe(data, "Checked before acting"),
    "probe_run": lambda data: _probe(data, "Probe"),
    "attempt_started": lambda data: f"{_attempt(data)} started",
    "attempt_succeeded": lambda data: f"{_attempt(data)} succeeded",
    "attempt_errored": _attempt_errored,
    "lease_acquired": _lease_taken,
    "lease_released": lambda data: f"Lease released by worker {data.get('owner')}",
    "lease_lost": _lease_lost,
    "resource_busy": _busy,
    "human_resolved": _resolved,
    "needs_human": lambda data: f"Needs a person: {data.get('reason')}",
    "shadow_finding": _finding,
    "payload_replaced": lambda data: "Payload replaced before a retry",
}


def _attempt(data: Mapping[str, object]) -> str:
    number = data.get("attempt")
    return "Attempt" if number is None else f"Attempt {number}"


def _compact(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(", ", ": "), default=str)
