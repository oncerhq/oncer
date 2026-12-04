"""The storage interface every ledger store implements."""

import builtins
from collections.abc import Sequence, Set
from typing import Protocol, runtime_checkable

from oncer.core.models import (
    ActionEvent,
    ActionPatch,
    ActionRow,
    EventFilter,
    LeaseOutcome,
    ListFilter,
    NewAction,
    NewEvent,
    NewShadowIssue,
    ShadowIssue,
    ShadowIssueFilter,
)
from oncer.core.redact import RedactedJson
from oncer.core.status import Status


@runtime_checkable
class LedgerStore(Protocol):
    """Durable storage for actions, their event logs and their leases.

    Fencing: a write that passes `owner` succeeds only if, in the same transaction,
    that owner still holds the action's lease; otherwise LeaseLostError.

    Lease time: each store judges lease expiry by its own clock, never the caller's,
    so workers on different machines agree on when a lease expires.
    """

    async def get_or_create(self, new: NewAction) -> ActionRow:
        """Insert a PENDING row (plus `intent_recorded`) unless it exists; return it."""
        ...

    async def get(self, action_id: str) -> ActionRow:
        """Return one action, or raise ActionNotFoundError."""
        ...

    async def replace_payload(
        self,
        action_id: str,
        payload_hash: str,
        payload: RedactedJson | None,
        owner: str | None = None,
    ) -> ActionRow:
        """Give a FAILED action a new payload and log `payload_replaced`.

        Raises StatusConflictError unless the action is FAILED, and LeaseLostError
        if `owner` is given and no longer holds the action's lease.
        """
        ...

    async def transition(
        self,
        action_id: str,
        from_: Set[Status],
        to: Status,
        patch: ActionPatch,
        owner: str | None = None,
    ) -> ActionRow:
        """Atomically move an action to `to` and log `status_changed`.

        Raises StatusConflictError if the current status is not in `from_`,
        IllegalTransitionError if the edge is not allowed, ActionNotFoundError,
        and LeaseLostError if `owner` is given and no longer holds the lease.
        """
        ...

    async def append_event(self, event: NewEvent) -> None:
        """Append one event to an existing action's log."""
        ...

    # `builtins.list` because the method named `list` shadows it in this class.
    async def list(self, filter: ListFilter) -> builtins.list[ActionRow]:
        """Return actions matching `filter`, newest first."""
        ...

    async def events(self, action_id: str) -> builtins.list[ActionEvent]:
        """Return an action's events in the order they were written."""
        ...

    async def find_events(self, filter: EventFilter) -> builtins.list[ActionEvent]:
        """Return events of any action matching `filter`, oldest first."""
        ...

    async def record_shadow_issue(self, issue: NewShadowIssue) -> None:
        """Record a shadow-mode problem that has no action ID."""
        ...

    async def shadow_issues(
        self, filter: ShadowIssueFilter
    ) -> builtins.list[ShadowIssue]:
        """Return recorded shadow-mode problems, newest first."""
        ...

    async def acquire_leases(
        self,
        action_id: str,
        shared_keys: Sequence[str],
        owner: str,
        ttl: float,
    ) -> LeaseOutcome:
        """Take the action's lease and every shared lease, all or nothing.

        Expired leases are taken over. If the action is IN_FLIGHT when its lease is
        taken, its worker is gone: the action moves to UNKNOWN (`lease_expired`) in
        the same transaction. Writes `lease_acquired` on success.
        """
        ...

    async def renew_leases(
        self,
        action_id: str,
        shared_keys: Sequence[str],
        owner: str,
        ttl: float,
    ) -> bool:
        """Extend leases `owner` still holds; False (and no change) if any was lost."""
        ...

    async def release_leases(
        self, action_id: str, shared_keys: Sequence[str], owner: str
    ) -> None:
        """Drop the leases `owner` holds; writes `lease_released` for the action."""
        ...

    async def recover_expired(self) -> builtins.list[str]:
        """Move IN_FLIGHT actions with an expired or missing lease to UNKNOWN.

        Also deletes expired leases. Returns the recovered action IDs.
        """
        ...
