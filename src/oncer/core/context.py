"""What an action and its probe learn about the current run."""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Context:
    """Passed to an action (if it declares a `ctx` parameter) and to its probe."""

    action_id: str
    attempt: int
    created_at: datetime
    last_attempt_at: datetime | None
    bucket: str | None
    window: tuple[datetime, datetime]
    """When this action could have taken effect: (intent recorded, now)."""
    keys_valid: bool = True
    """False only in shadow mode when the business keys were invalid: `action_id`
    is then a per-call placeholder, not a ledger ID."""

    @property
    def idempotency_key(self) -> str:
        """The key to pass to systems with native idempotency: the action ID."""
        return self.action_id
