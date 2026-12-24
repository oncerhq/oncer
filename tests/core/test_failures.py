import asyncio

import pytest

from oncer.core.failures import (
    DefinitiveFailure,
    classify_error,
    classify_http_status,
    describe_error,
)


class ReadTimeout(Exception):
    """Like httpx's: raised with an empty message."""


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ReadTimeout(""), "ReadTimeout"),
        (ReadTimeout(), "ReadTimeout"),
        (ReadTimeout("  "), "ReadTimeout"),
        (TimeoutError("slow"), "TimeoutError: slow"),
    ],
)
def test_describe_error_drops_an_empty_message(
    error: BaseException, expected: str
) -> None:
    assert describe_error(error) == expected


def test_definitive_failure_is_definitive_even_with_a_classifier() -> None:
    assert classify_error(DefinitiveFailure("x"), lambda e: "ambiguous") == "definitive"


def test_unclassified_errors_are_ambiguous() -> None:
    assert classify_error(ValueError("x")) == "ambiguous"


@pytest.mark.parametrize(
    ("verdict", "expected"),
    [
        ("definitive", "definitive"),
        ("ambiguous", "ambiguous"),
        (None, "ambiguous"),
        ("bogus", "ambiguous"),
    ],
)
def test_classifier_verdicts(verdict: object, expected: str) -> None:
    assert classify_error(ValueError(), lambda e: verdict) == expected  # type: ignore[arg-type,return-value]


def test_classifier_is_not_consulted_for_cancellation() -> None:
    assert (
        classify_error(asyncio.CancelledError(), lambda e: "definitive") == "ambiguous"
    )


def test_raising_classifier_means_ambiguous(caplog: pytest.LogCaptureFixture) -> None:
    def broken(error: BaseException) -> None:
        raise RuntimeError("secret detail")

    assert classify_error(ValueError(), broken) == "ambiguous"
    assert "RuntimeError" in caplog.text
    assert "secret detail" not in caplog.text


@pytest.mark.parametrize("code", [400, 401, 403, 404, 422])
def test_client_errors_are_definitive(code: int) -> None:
    assert classify_http_status(code) == "definitive"


@pytest.mark.parametrize("code", [408, 409, 429, 500, 502, 503, 504])
def test_timeouts_conflicts_throttles_and_server_errors_are_ambiguous(
    code: int,
) -> None:
    assert classify_http_status(code) == "ambiguous"


def test_success_status_is_rejected() -> None:
    with pytest.raises(ValueError):
        classify_http_status(201)
