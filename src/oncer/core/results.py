"""What an action returns to the agent, and what a probe returns to Oncer."""

from collections.abc import Iterator
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_serializer
from pydantic_core import to_jsonable_python

from oncer.core.redact import redact
from oncer.core.status import Status

T = TypeVar("T")

ProbeKind = Literal["found", "not_found", "ambiguous"]

ResultReason = Literal["busy"]
"""Why a result needs telling apart from an ordinary one of the same status."""


class AgentMessages(BaseModel):
    """What the agent is told it may say, per outcome."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    committed: str = "The action completed. You may confirm it to the user."
    failed: str = "The action did not happen. You may retry or tell the user it failed."
    unknown: str = (
        "Do not call this tool again. Tell the user the result is being verified."
    )
    needs_human: str = (
        "Do not call this tool again. The result could not be confirmed automatically"
        " and needs a person to check it. Tell the user it is unconfirmed."
    )
    in_progress: str = (
        "Another worker is processing this. Do not retry."
        " Tell the user it is in progress."
    )
    busy: str = "The resource is busy. Nothing was done. Try again shortly."


class ProbeResult(BaseModel):
    """What a probe found in the external system."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: ProbeKind
    external_ref: str | None = None
    # Any JSON-convertible data; Oncer redacts it before storing.
    evidence: object = None

    @classmethod
    def found(
        cls, external_ref: str | None = None, evidence: object = None
    ) -> "ProbeResult":
        """The effect exists."""
        return cls(kind="found", external_ref=external_ref, evidence=evidence)

    @classmethod
    def not_found(cls, evidence: object = None) -> "ProbeResult":
        """The effect does not exist."""
        return cls(kind="not_found", evidence=evidence)

    @classmethod
    def ambiguous(cls, evidence: object = None) -> "ProbeResult":
        """Can't tell (e.g. two matching records); a human must decide."""
        return cls(kind="ambiguous", evidence=evidence)


class OncerResult(BaseModel, Generic[T]):
    """The honest outcome of an action: COMMITTED, FAILED or UNKNOWN, never a guess.

    `value` is the raw return value, in memory only; every serialised form of the
    result (dump, JSON, repr, str) redacts it.
    """

    # arbitrary_types_allowed: `value` is whatever the wrapped function returned.
    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    action_id: str
    status: Status
    value: T | None = None
    external_ref: str | None = None
    evidence: JsonValue = None
    agent_message: str
    attempts: int
    reason: ResultReason | None = None
    """Set when the status alone would mislead: "busy" is a FAILED that never ran."""
    retryable: bool = False
    """True when calling again as-is is expected to work (e.g. a busy resource)."""
    needs_human: bool = False
    """True when Oncer can't settle an UNKNOWN by itself (no probe, or the probe was
    ambiguous): a person must check and resolve it with `oncer.resolve()`."""
    shadow: bool = False
    """True when the action ran in shadow mode: the call went through as-is and
    Oncer only recorded it, so the status is the call's own outcome, not one Oncer
    enforced (no duplicate was blocked, no outcome checked)."""
    sensitive_fields: tuple[str, ...] = Field(default=(), exclude=True, repr=False)

    @field_serializer("value")
    def _serialise_value(self, value: T | None) -> JsonValue:
        return self.redacted_value()

    def redacted_value(self) -> JsonValue:
        """The value as JSON, with secrets and declared sensitive fields redacted."""
        if self.value is None:
            return None
        # Unconvertible objects become a type tag, never their (unredacted) repr.
        jsonable = to_jsonable_python(
            self.value, fallback=lambda item: f"<{type(item).__name__}>"
        )
        return redact(jsonable, self.sensitive_fields).value

    def __repr_args__(self) -> Iterator[tuple[str | None, Any]]:
        # Any: mirrors pydantic's own signature for repr arguments.
        for name, item in super().__repr_args__():
            yield name, self.redacted_value() if name == "value" else item

    def __str__(self) -> str:
        return f"{self.status}: {self.agent_message} ({self.action_id})"
