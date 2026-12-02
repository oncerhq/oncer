"""Fixed-width ISO-8601 UTC timestamps, so stored times sort correctly as text."""

import re
from datetime import UTC, datetime

TIMESTAMP_LENGTH = len("2026-12-02T10:00:00.000000Z")

_TIMESTAMP = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})\.(\d{6})Z$")


def format_timestamp(moment: datetime) -> str:
    """Format an aware datetime as `YYYY-MM-DDTHH:MM:SS.ffffffZ` in UTC."""
    if moment.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    utc = moment.astimezone(UTC)
    # Explicit padding: strftime's %Y doesn't zero-pad years < 1000 on every platform.
    return (
        f"{utc.year:04d}-{utc.month:02d}-{utc.day:02d}"
        f"T{utc.hour:02d}:{utc.minute:02d}:{utc.second:02d}.{utc.microsecond:06d}Z"
    )


def now_timestamp() -> str:
    """Return the current time as a fixed-width UTC timestamp."""
    return format_timestamp(datetime.now(UTC))


def parse_timestamp(text: str) -> datetime:
    """Parse a timestamp written by `format_timestamp` into an aware UTC datetime."""
    match = _TIMESTAMP.match(text)
    if match is None:
        raise ValueError(f"not a fixed-width UTC timestamp: {text!r}")
    year, month, day, hour, minute, second, micro = (
        int(part) for part in match.groups()
    )
    return datetime(year, month, day, hour, minute, second, micro, tzinfo=UTC)
