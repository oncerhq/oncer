"""Faults the demo CRM can inject, set per request (query), at start (env) or live."""

import threading
from collections.abc import Iterable
from urllib.parse import parse_qsl

from pydantic import BaseModel, ConfigDict, Field


class Faults(BaseModel):
    """How the next saves misbehave. Everything is off by default."""

    model_config = ConfigDict(extra="forbid")

    slow_save: float = Field(default=0.0, ge=0)
    """Save, then answer only after this many seconds."""
    drop_response: bool = False
    """Save, then never answer."""
    drop_before_save: bool = False
    """Never save and never answer."""
    error_after_commit: bool = False
    """Save, then answer 500."""
    visibility_delay: float = Field(default=0.0, ge=0)
    """New records show up in search only this many seconds after they're saved."""
    reject_duplicates: bool = False
    """Refuse a second opportunity with the same email (off: like a real legacy CRM)."""
    times: int | None = Field(default=None, ge=1)
    """Apply the save faults to the next N saves only, then switch them off."""

    @classmethod
    def parse(cls, pairs: Iterable[tuple[str, str]]) -> "Faults":
        """Build from `name=value` pairs, ignoring names that aren't faults."""
        known = {name: value for name, value in pairs if name in cls.model_fields}
        return cls.model_validate(known)

    @classmethod
    def from_text(cls, text: str) -> "Faults":
        """Parse `slow_save=2&drop_response=true` (the DEMO_CRM_FAULTS format)."""
        return cls.parse(parse_qsl(text))

    def save_faults_on(self) -> bool:
        """True if any fault changes what happens to a save."""
        return (
            self.slow_save > 0
            or self.drop_response
            or self.drop_before_save
            or self.error_after_commit
        )


class FaultState:
    """The live faults, shared by all requests; `times` counts down per save."""

    def __init__(self, faults: Faults) -> None:
        self._faults = faults
        self._lock = threading.Lock()

    def current(self) -> Faults:
        """The faults now in force."""
        with self._lock:
            return self._faults

    def set(self, faults: Faults) -> None:
        """Replace the live faults."""
        with self._lock:
            self._faults = faults

    def take_for_save(self) -> Faults:
        """The faults for one save, counting it against `times`."""
        with self._lock:
            faults = self._faults
            if faults.times is not None and faults.save_faults_on():
                left = faults.times - 1
                self._faults = (
                    faults.model_copy(update={"times": left})
                    if left
                    else Faults(
                        visibility_delay=faults.visibility_delay,
                        reject_duplicates=faults.reject_duplicates,
                    )
                )
            return faults
