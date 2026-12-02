from datetime import UTC, datetime, timedelta, timezone

import pytest

from oncer.core.timestamps import (
    TIMESTAMP_LENGTH,
    format_timestamp,
    now_timestamp,
    parse_timestamp,
)


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (datetime(2026, 12, 2, 10, 0, tzinfo=UTC), "2026-12-02T10:00:00.000000Z"),
        (datetime(2026, 1, 5, 3, 4, 5, 7, tzinfo=UTC), "2026-01-05T03:04:05.000007Z"),
        (datetime(1, 1, 1, tzinfo=UTC), "0001-01-01T00:00:00.000000Z"),
        (
            datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC),
            "9999-12-31T23:59:59.999999Z",
        ),
    ],
)
def test_formats_fixed_width_utc(moment: datetime, expected: str) -> None:
    assert format_timestamp(moment) == expected
    assert len(expected) == TIMESTAMP_LENGTH


def test_converts_other_timezones_to_utc() -> None:
    sao_paulo = timezone(timedelta(hours=-3))
    moment = datetime(2026, 12, 2, 7, 30, tzinfo=sao_paulo)
    assert format_timestamp(moment) == "2026-12-02T10:30:00.000000Z"


def test_rejects_naive_datetimes() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        format_timestamp(datetime(2026, 12, 2, 10, 0))


def test_text_order_matches_time_order() -> None:
    base = datetime(2026, 12, 2, 23, 59, 59, 999999, tzinfo=UTC)
    moments = [base + timedelta(microseconds=step * 7919) for step in range(-50, 50)]
    moments += [datetime(999, 1, 1, tzinfo=UTC), datetime(10, 1, 1, tzinfo=UTC)]
    as_text = [format_timestamp(moment) for moment in moments]
    assert sorted(as_text) == [format_timestamp(moment) for moment in sorted(moments)]


def test_now_timestamp_is_fixed_width_utc() -> None:
    stamp = now_timestamp()
    assert len(stamp) == TIMESTAMP_LENGTH
    assert stamp.endswith("Z")


@pytest.mark.parametrize(
    "moment",
    [
        datetime(2026, 12, 2, 10, 0, tzinfo=UTC),
        datetime(1, 1, 1, tzinfo=UTC),
        datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC),
    ],
)
def test_parse_round_trips(moment: datetime) -> None:
    parsed = parse_timestamp(format_timestamp(moment))
    assert parsed == moment
    assert parsed.tzinfo is UTC


@pytest.mark.parametrize(
    "text",
    [
        "2026-12-02T10:00:00Z",
        "2026-12-02T10:00:00.000000+00:00",
        "2026-12-02 10:00:00.000000Z",
        "2026-13-02T10:00:00.000000Z",
    ],
)
def test_parse_rejects_other_formats(text: str) -> None:
    with pytest.raises(ValueError):
        parse_timestamp(text)
