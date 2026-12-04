"""`--since` values: a span back from now ("30m", "7d") or a UTC date/time."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

_SPAN = re.compile(r"^(\d+)([mhdw])$")
_UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}
_NAMES = {"m": "minute", "h": "hour", "d": "day", "w": "week"}


@dataclass(frozen=True)
class Since:
    """A start time and how to say it in a sentence."""

    at: datetime
    label: str


def parse_since(text: str, now: datetime) -> Since:
    """Parse "30m", "1h", "7d", "2w", or an ISO date/time (UTC if no zone given)."""
    span = _SPAN.match(text.strip())
    if span:
        amount, unit = int(span.group(1)), span.group(2)
        if amount == 0:
            raise ValueError("--since must be longer than 0")
        name = _NAMES[unit] if amount == 1 else f"{amount} {_NAMES[unit]}s"
        delta = timedelta(**{_UNITS[unit]: amount})
        return Since(at=now - delta, label=f"last {name}")
    try:
        at = datetime.fromisoformat(text.strip())
    except ValueError:
        raise ValueError(
            f"can't read --since {text!r}; use 30m, 12h, 7d, 2w or a date like"
            " 2026-12-01"
        ) from None
    at = at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    return Since(at=at, label=f"since {format_time(at)}")


def format_time(moment: datetime) -> str:
    """A UTC time to the second, e.g. 2026-12-04 09:00:12Z."""
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%SZ")
