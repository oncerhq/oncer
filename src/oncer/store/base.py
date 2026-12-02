"""The storage interface every ledger store implements."""

import builtins
from collections.abc import Set
from typing import Protocol, runtime_checkable

from oncer.core.models import (
    ActionEvent,
    ActionPatch,
    ActionRow,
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
    """Durable storage for actions and their event logs. Lease methods arrive in M4."""

    async def get_or_create(self, new: NewAction) -> ActionRow:
        """Insert a PENDING row (plus `intent_recorded`) unless it exists; return it."""
        ...

    async def get(self, action_id: str) -> ActionRow:
        """Return one action, or raise ActionNotFoundError."""
        ...

    async def replace_payload(
        self, action_id: str, payload_hash: str, payload: RedactedJson | None
    ) -> ActionRow:
        """Give a FAILED action a new payload and log `payload_replaced`.

        Raises StatusConflictError unless the action is FAILED.
        """
        ...

    async def transition(
        self, action_id: str, from_: Set[Status], to: Status, patch: ActionPatch
    ) -> ActionRow:
        """Atomically move an action to `to` and log `status_changed`.

        Raises StatusConflictError if the current status is not in `from_`,
        IllegalTransitionError if the edge is not allowed, and ActionNotFoundError.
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

    async def record_shadow_issue(self, issue: NewShadowIssue) -> None:
        """Record a shadow-mode problem that has no action ID."""
        ...

    async def shadow_issues(
        self, filter: ShadowIssueFilter
    ) -> builtins.list[ShadowIssue]:
        """Return recorded shadow-mode problems, newest first."""
        ...
