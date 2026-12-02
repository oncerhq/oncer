"""Ledger rows, patches and events, as passed between the core and the stores."""

import re
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from oncer.core.redact import RedactedJson, RedactedText
from oncer.core.status import Status

_RESOLVED_BY = re.compile(r"^(probe|response|native_idempotency|human:.+)$")


class Mode(StrEnum):
    """Whether Oncer enforces its decisions or only records what it would do."""

    ENFORCE = "enforce"
    SHADOW = "shadow"


class EventType(StrEnum):
    """Kinds of entries in an action's append-only event log."""

    INTENT_RECORDED = "intent_recorded"
    GUARD_CHECKED = "guard_checked"
    ATTEMPT_STARTED = "attempt_started"
    ATTEMPT_SUCCEEDED = "attempt_succeeded"
    ATTEMPT_ERRORED = "attempt_errored"
    PROBE_RUN = "probe_run"
    STATUS_CHANGED = "status_changed"
    LEASE_ACQUIRED = "lease_acquired"
    LEASE_RELEASED = "lease_released"
    HUMAN_RESOLVED = "human_resolved"
    SHADOW_FINDING = "shadow_finding"
    NEEDS_HUMAN = "needs_human"


class _Model(BaseModel):
    # arbitrary_types_allowed: RedactedJson/RedactedText are checked with isinstance.
    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)


class NewAction(_Model):
    """The intent to record before an action runs. JSON fields must be redacted."""

    action_id: str = Field(min_length=1)
    action_type: str = Field(min_length=1)
    connector: str = Field(min_length=1)
    business_keys: RedactedJson
    payload_hash: str = Field(min_length=1)
    payload: RedactedJson | None = None
    mode: Mode


class ActionPatch(_Model):
    """Fields to change alongside a status transition; None leaves a field as is."""

    external_ref: str | None = None
    evidence: RedactedJson | None = None
    shadow_findings: RedactedJson | None = None
    last_error: RedactedText | None = None
    resolved_by: str | None = None
    increment_attempts: bool = False

    @field_validator("resolved_by")
    @classmethod
    def _check_resolved_by(cls, value: str | None) -> str | None:
        if value is not None and _RESOLVED_BY.match(value) is None:
            raise ValueError(
                "resolved_by must be probe, response, native_idempotency"
                " or human:<name>"
            )
        return value


class ActionRow(_Model):
    """One row of the action ledger, as stored."""

    action_id: str
    action_type: str
    connector: str
    business_keys: JsonValue
    payload_hash: str
    payload: JsonValue
    mode: Mode
    status: Status
    attempts: int
    external_ref: str | None
    evidence: JsonValue
    shadow_findings: JsonValue
    last_error: str | None
    created_at: datetime
    updated_at: datetime
    resolved_by: str | None


class NewEvent(_Model):
    """An event to append to an action's log. `data` must be redacted."""

    action_id: str = Field(min_length=1)
    type: EventType
    data: RedactedJson | None = None


class ActionEvent(_Model):
    """One stored entry in an action's event log."""

    id: int
    action_id: str
    at: datetime
    type: EventType
    data: JsonValue


class ListFilter(_Model):
    """Which actions `LedgerStore.list` returns, newest first."""

    status: Status | None = None
    connector: str | None = None
    action_type: str | None = None
    since: datetime | None = None
    limit: int = Field(default=100, ge=1, le=10_000)
