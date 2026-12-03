"""An action's event log as readable lines (the demo now; `oncer timeline` later)."""

import json
from collections.abc import Mapping, Sequence

from oncer.core.models import ActionEvent

# Lease bookkeeping a reader doesn't need: who owned it, until when.
_HIDDEN_KEYS = frozenset({"owner", "expires_at", "shared_keys"})


def format_timeline(events: Sequence[ActionEvent]) -> list[str]:
    """One line per event: seconds since the first event, the event, its details.

    Event data is already redacted when stored, so the lines are safe to print.
    """
    if not events:
        return []
    start = events[0].at
    width = max(len(event.type_name) for event in events)
    lines = []
    for event in events:
        offset = (event.at - start).total_seconds()
        detail = _detail(event.type_name, event.data)
        elapsed = f"+{offset:.2f}s"
        lines.append(f"{elapsed:>8}  {event.type_name:<{width}}  {detail}".rstrip())
    return lines


def _detail(kind: str, data: object) -> str:
    if not isinstance(data, Mapping):
        return "" if data is None else _compact(data)
    if kind == "intent_recorded":
        return f"{data.get('action_type')} ({data.get('mode')} mode)"
    if kind == "status_changed":
        return f"{data.get('from')} -> {data.get('to')}"
    if kind in ("attempt_started", "attempt_succeeded"):
        return f"attempt {data.get('attempt')}"
    if kind == "attempt_errored":
        classification = data.get("classification")
        suffix = f" ({classification})" if classification else ""
        return f"{data.get('message', data.get('error_type'))}{suffix}"
    if kind in ("probe_run", "guard_checked"):
        return _probe(data)
    if kind == "human_resolved":
        note = f": {data['note']}" if data.get("note") else ""
        return f"{data.get('outcome')} by {data.get('by')}{note}"
    if kind == "needs_human":
        return str(data.get("reason", ""))
    shown = {key: value for key, value in data.items() if key not in _HIDDEN_KEYS}
    return _compact(shown) if shown else ""


def _probe(data: Mapping[str, object]) -> str:
    if "error_type" in data:
        return f"probe error: {data.get('message', data['error_type'])}"
    parts = [str(data.get("kind"))]
    if data.get("external_ref") is not None:
        parts.append(f"ref {data['external_ref']}")
    if data.get("evidence") is not None:
        parts.append(f"evidence {_compact(data['evidence'])}")
    return ", ".join(parts)


def _compact(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(", ", ": "), default=str)
