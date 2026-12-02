"""Fixed-width ISO-8601 UTC timestamps, so stored times sort correctly as text."""

from datetime import UTC, datetime

TIMESTAMP_LENGTH = len("2026-12-02T10:00:00.000000Z")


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
