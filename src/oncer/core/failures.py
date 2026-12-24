"""Deciding whether an error means "it definitely didn't happen" or "we don't know"."""

import logging
from collections.abc import Callable
from typing import Literal

from oncer.core.errors import OncerError

logger = logging.getLogger("oncer")

ErrorClass = Literal["definitive", "ambiguous"]

ErrorClassifier = Callable[[BaseException], ErrorClass | None]
"""Returns a verdict for errors it recognises, or None to fall back to the default."""


class DefinitiveFailure(OncerError):
    """Raise from an action when the external system clearly rejected it.

    Use it for validation and auth errors: Oncer marks the action FAILED. Any other
    exception is treated as ambiguous and the action becomes UNKNOWN.
    """


def describe_error(error: BaseException) -> str:
    """ "Type: message", or just "Type" when the message is empty (e.g. httpx timeouts).

    Not redacted: pass the text through `redact_text()` before storing it.
    """
    name = type(error).__name__
    message = str(error).strip()
    return f"{name}: {message}" if message else name


def classify_error(
    error: BaseException, classifier: ErrorClassifier | None = None
) -> ErrorClass:
    """Classify an action's error; unrecognised errors are ambiguous."""
    if isinstance(error, DefinitiveFailure):
        return "definitive"
    if classifier is None or not isinstance(error, Exception):
        return "ambiguous"
    try:
        verdict = classifier(error)
    except Exception as classifier_error:
        # A broken classifier must not turn an unknown outcome into a failure.
        logger.warning(
            "oncer: classify_error raised %s; treating error as ambiguous",
            type(classifier_error).__name__,
        )
        return "ambiguous"
    return verdict if verdict in ("definitive", "ambiguous") else "ambiguous"


def classify_http_status(status_code: int) -> ErrorClass:
    """Classify an HTTP error status: 4xx is definitive except 408, 409 and 429."""
    if status_code < 400:
        raise ValueError(f"{status_code} is not an error status")
    if 400 <= status_code < 500 and status_code not in (408, 409, 429):
        return "definitive"
    return "ambiguous"
