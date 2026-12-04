from datetime import UTC, datetime, timedelta, timezone

import pytest

from oncer.cli.durations import format_time, parse_since

NOW = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("text", "delta", "label"),
    [
        ("30m", timedelta(minutes=30), "last 30 minutes"),
        ("1h", timedelta(hours=1), "last hour"),
        ("7d", timedelta(days=7), "last 7 days"),
        (" 2w ", timedelta(weeks=2), "last 2 weeks"),
    ],
)
def test_spans_count_back_from_now(text: str, delta: timedelta, label: str) -> None:
    since = parse_since(text, NOW)
    assert (since.at, since.label) == (NOW - delta, label)


def test_dates_are_utc_unless_they_say_otherwise() -> None:
    assert parse_since("2026-12-01", NOW).at == datetime(2026, 12, 1, tzinfo=UTC)
    since = parse_since("2026-12-01T10:00:00+02:00", NOW)
    assert since.at == datetime(2026, 12, 1, 8, tzinfo=UTC)
    assert since.label == "since 2026-12-01 08:00:00Z"


@pytest.mark.parametrize("text", ["0d", "7 days", "yesterday", "-1h", ""])
def test_unreadable_values_say_what_works(text: str) -> None:
    with pytest.raises(ValueError, match="longer than 0|use 30m"):
        parse_since(text, NOW)


def test_format_time_is_utc_to_the_second() -> None:
    local = datetime(2026, 12, 4, 14, 30, 5, 999, tzinfo=timezone(timedelta(hours=5)))
    assert format_time(local) == "2026-12-04 09:30:05Z"
