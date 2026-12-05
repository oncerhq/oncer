"""What a successful call's value tells the ledger: its external ref, and the kept
result. Shared by enforce and shadow mode, so both record the same thing."""

import logging
from dataclasses import dataclass

from pydantic_core import to_jsonable_python

from oncer.core.redact import RedactedJson, redact
from oncer.core.spec import ActionSpec

logger = logging.getLogger("oncer")


@dataclass(frozen=True)
class SuccessRecord:
    """What to store about a success, and which extractors failed (by type)."""

    external_ref: str | None = None
    evidence: RedactedJson | None = None
    external_ref_error: str | None = None
    result_evidence_error: str | None = None

    def event_data(self) -> dict[str, object]:
        """The extractor failures, for the ATTEMPT_SUCCEEDED event."""
        data: dict[str, object] = {}
        if self.external_ref_error is not None:
            data["external_ref_error"] = self.external_ref_error
        if self.result_evidence_error is not None:
            data["result_evidence_error"] = self.result_evidence_error
        return data


def read_success(spec: ActionSpec, value: object) -> SuccessRecord:
    """Run the action's extractors on `value`. Never raises an Exception."""
    ref, ref_error = _external_ref(spec, value)
    evidence, evidence_error = _result_evidence(spec, value)
    return SuccessRecord(ref, evidence, ref_error, evidence_error)


def jsonable(value: object) -> object:
    """`value` as JSON-ready data; unknown objects become "<TypeName>"."""
    return to_jsonable_python(value, fallback=lambda item: f"<{type(item).__name__}>")


def _external_ref(spec: ActionSpec, value: object) -> tuple[str | None, str | None]:
    if spec.external_ref is None:
        return None, None
    try:
        ref = spec.external_ref(value)
    except Exception as error:
        # The call succeeded; a broken extractor must not hide that.
        logger.warning("oncer: external_ref raised %s", type(error).__name__)
        return None, type(error).__name__
    return (None if ref is None else str(ref)), None


def _result_evidence(
    spec: ActionSpec, value: object
) -> tuple[RedactedJson | None, str | None]:
    if spec.result_evidence is None:
        return None, None
    try:
        kept = jsonable(spec.result_evidence(value))
        return redact(kept, spec.sensitive_fields), None
    except Exception as error:
        # The call succeeded; a broken extractor must not hide that.
        logger.warning("oncer: result_evidence raised %s", type(error).__name__)
        return None, type(error).__name__
