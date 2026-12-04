"""Ledger rows, patches and events, as passed between the core and the stores."""

import re
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_serializer,
    field_validator,
)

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
    PAYLOAD_REPLACED = "payload_replaced"
    LEASE_LOST = "lease_lost"
    RESOURCE_BUSY = "resource_busy"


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


class UnknownEventType(_Model):
    """An event type this version doesn't know (e.g. written by a newer Oncer)."""

    name: str


def parse_event_type(raw: str) -> EventType | UnknownEventType:
    """Read a stored event type, keeping unknown ones instead of failing."""
    try:
        return EventType(raw)
    except ValueError:
        return UnknownEventType(name=raw)


class ActionEvent(_Model):
    """One stored entry in an action's event log."""

    id: int
    action_id: str
    at: datetime
    type: EventType | UnknownEventType
    data: JsonValue

    @property
    def type_name(self) -> str:
        """The event type as stored, for display; works for unknown types too."""
        if isinstance(self.type, UnknownEventType):
            return self.type.name
        return self.type.value

    @field_serializer("type")
    def _serialise_type(self, value: EventType | UnknownEventType) -> str:
        # JSON output keeps the raw name, so known and unknown types look the same.
        return self.type_name


class ListFilter(_Model):
    """Which actions `LedgerStore.list` returns, newest first."""

    status: Status | None = None
    connector: str | None = None
    action_type: str | None = None
    since: datetime | None = None
    limit: int = Field(default=100, ge=1, le=10_000)


LeaseOutcome = Literal["acquired", "action_busy", "shared_busy"]
"""Result of trying to take an action's lease plus its shared-resource leases."""


class EventFilter(_Model):
    """Which events `LedgerStore.find_events` returns, oldest first, across actions."""

    since: datetime | None = None
    types: tuple[EventType, ...] = ()
    """Empty means every type."""
    limit: int = Field(default=10_000, ge=1, le=1_000_000)


class ShadowIssueType(StrEnum):
    """Shadow-mode problems that happen before an action ID exists."""

    INVALID_BUSINESS_KEYS = "invalid_business_keys"


class NewShadowIssue(_Model):
    """A shadow-mode problem to record. Holds no payload or message text."""

    action_type: str = Field(min_length=1)
    connector: str = Field(min_length=1)
    issue: ShadowIssueType
    # A class name only: exception messages may echo payload values.
    error_type: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_.]*$")


class ShadowIssue(_Model):
    """A stored shadow-mode problem."""

    id: int
    at: datetime
    action_type: str
    connector: str
    # Plain text on read, so issue types added later still load.
    issue: str
    error_type: str | None


class ShadowIssueFilter(_Model):
    """Which issues `LedgerStore.shadow_issues` returns, newest first."""

    since: datetime | None = None
    limit: int = Field(default=100, ge=1, le=10_000)
