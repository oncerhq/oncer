"""The action status machine: which trigger may move an action from which status."""

from enum import StrEnum
from types import MappingProxyType

from oncer.core.errors import IllegalTransitionError


class Status(StrEnum):
    """Lifecycle status of an action in the ledger."""

    PENDING = "PENDING"
    IN_FLIGHT = "IN_FLIGHT"
    COMMITTED = "COMMITTED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


class Trigger(StrEnum):
    """What caused a status change."""

    EXECUTE_STARTED = "execute_started"
    RETRY_STARTED = "retry_started"
    GUARD_FOUND = "guard_found"
    GUARD_AMBIGUOUS = "guard_ambiguous"
    RESPONSE_SUCCEEDED = "response_succeeded"
    RESPONSE_FAILED = "response_failed"
    RESPONSE_UNCLEAR = "response_unclear"
    LEASE_EXPIRED = "lease_expired"
    PROBE_FOUND = "probe_found"
    PROBE_NOT_FOUND = "probe_not_found"
    PROBE_AMBIGUOUS = "probe_ambiguous"
    HUMAN_COMMITTED = "human_committed"
    HUMAN_FAILED = "human_failed"


TRANSITIONS: MappingProxyType[tuple[Status, Trigger], Status] = MappingProxyType(
    {
        (Status.PENDING, Trigger.EXECUTE_STARTED): Status.IN_FLIGHT,
        (Status.PENDING, Trigger.GUARD_FOUND): Status.COMMITTED,
        (Status.PENDING, Trigger.GUARD_AMBIGUOUS): Status.UNKNOWN,
        (Status.IN_FLIGHT, Trigger.RESPONSE_SUCCEEDED): Status.COMMITTED,
        (Status.IN_FLIGHT, Trigger.RESPONSE_FAILED): Status.FAILED,
        (Status.IN_FLIGHT, Trigger.RESPONSE_UNCLEAR): Status.UNKNOWN,
        (Status.IN_FLIGHT, Trigger.LEASE_EXPIRED): Status.UNKNOWN,
        (Status.UNKNOWN, Trigger.PROBE_FOUND): Status.COMMITTED,
        (Status.UNKNOWN, Trigger.HUMAN_COMMITTED): Status.COMMITTED,
        (Status.UNKNOWN, Trigger.PROBE_NOT_FOUND): Status.FAILED,
        (Status.UNKNOWN, Trigger.HUMAN_FAILED): Status.FAILED,
        (Status.UNKNOWN, Trigger.PROBE_AMBIGUOUS): Status.UNKNOWN,
        (Status.FAILED, Trigger.RETRY_STARTED): Status.IN_FLIGHT,
        (Status.FAILED, Trigger.GUARD_FOUND): Status.COMMITTED,
        (Status.FAILED, Trigger.GUARD_AMBIGUOUS): Status.UNKNOWN,
    }
)
"""Every legal (status, trigger) pair and the status it leads to."""

ALLOWED_EDGES: frozenset[tuple[Status, Status]] = frozenset(
    (source, target) for (source, _), target in TRANSITIONS.items()
)
"""Every legal (from, to) status pair, whatever the trigger."""


def next_status(current: Status, trigger: Trigger) -> Status:
    """Return the status `trigger` moves an action to from `current`, or raise."""
    target = TRANSITIONS.get((current, trigger))
    if target is None:
        raise IllegalTransitionError(f"{trigger} is not allowed from {current}")
    return target


def statuses_accepting(trigger: Trigger) -> frozenset[Status]:
    """Return every status from which `trigger` is legal."""
    return frozenset(source for source, known in TRANSITIONS if known is trigger)


def ensure_edge_allowed(source: Status, target: Status) -> None:
    """Raise IllegalTransitionError unless some trigger moves `source` to `target`."""
    if (source, target) not in ALLOWED_EDGES:
        raise IllegalTransitionError(f"{source} -> {target} is not allowed")
