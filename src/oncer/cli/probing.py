"""`shadow-report --probe`: run each flagged action's own probe against the system.

Probing only records evidence (a `probe_run` event tagged `shadow-report`). Status
changes happen only with `--apply`, and then exactly as the executor would make
them.
"""

import asyncio
import importlib
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from pydantic_core import to_jsonable_python

from oncer.action import declared_actions
from oncer.cli.commands import waiting_for_a_person
from oncer.cli.stores import CliError
from oncer.core.clock import SystemClock
from oncer.core.context import Context
from oncer.core.failures import describe_error
from oncer.core.leases import acquire
from oncer.core.ledger import apply_trigger
from oncer.core.models import ActionPatch, ActionRow, EventType, NewEvent
from oncer.core.payload import Call, rebuild_call
from oncer.core.redact import REDACTED, redact, redact_text, sensitive_values
from oncer.core.results import ProbeResult
from oncer.core.spec import ActionSpec
from oncer.core.status import Status, Trigger
from oncer.store.base import LedgerStore

PROBE_TIMEOUT_SECONDS = 30.0
REDACTED_PAYLOAD_REASON = (
    "probe ran on a redacted payload, so the match can't be trusted"
)
SOURCE = "shadow-report"
_LEASE_TTL_SECONDS = 30.0

SkipReason = Literal[
    "not_imported",
    "declared_twice",
    "no_probe",
    "payload_not_stored",
    "payload_redacted",
    "payload_mismatch",
    "probe_error",
]
ApplyOutcome = Literal["committed", "failed", "needs_human", "busy", "unchanged"]


@dataclass(frozen=True)
class ProbeCheck:
    """One action's probe result, or why it couldn't be checked."""

    action_id: str
    result: ProbeResult | None = None
    skipped: SkipReason | None = None
    detail: str | None = None
    on_redacted_payload: bool = False
    """The probe ran with redacted values, so `--apply` never trusts it."""


def import_modules(names: Sequence[str]) -> None:
    """Import the modules that declare the actions, as `python -m` would find them."""
    if os.getcwd() not in sys.path:
        sys.path.insert(0, os.getcwd())
    for name in names:
        try:
            importlib.import_module(name)
        except Exception as error:
            raise CliError(
                f"couldn't import {name} ({type(error).__name__}: {error})"
            ) from None


async def check_action(store: LedgerStore, row: ActionRow) -> ProbeCheck:
    """Run the action's probe on its stored payload and record what it said."""
    actions = declared_actions(row.action_type)
    if not actions:
        return ProbeCheck(row.action_id, skipped="not_imported")
    if len(actions) > 1:
        return ProbeCheck(row.action_id, skipped="declared_twice")
    action = actions[0]
    if action.spec.probe is None:
        return ProbeCheck(row.action_id, skipped="no_probe")
    if not isinstance(row.payload, Mapping):
        return ProbeCheck(row.action_id, skipped="payload_not_stored")
    redacted = _has_redacted_values(row.payload)
    try:
        call = rebuild_call(action.__wrapped__, row.payload)
    except Exception as error:
        reason: SkipReason = "payload_redacted" if redacted else "payload_mismatch"
        return ProbeCheck(row.action_id, skipped=reason, detail=type(error).__name__)
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            result = await action.spec.run_probe(call, _context(row))
    except Exception as error:
        await _record(
            store, row.action_id, action.spec, _error_data(error, call, action.spec)
        )
        return ProbeCheck(
            row.action_id, skipped="probe_error", detail=type(error).__name__
        )
    await _record(store, row.action_id, action.spec, _result_data(result))
    if redacted and result.kind == "not_found":
        # The probe may have searched for "[REDACTED]": for the report, finding
        # something is evidence, finding nothing is not.
        return ProbeCheck(
            row.action_id,
            skipped="payload_redacted",
            detail="not_found",
            on_redacted_payload=True,
        )
    return ProbeCheck(row.action_id, result=result, on_redacted_payload=redacted)


async def apply_check(
    store: LedgerStore, row: ActionRow, check: ProbeCheck
) -> ApplyOutcome:
    """Move an UNKNOWN action as the executor would after this probe result.

    Found becomes COMMITTED, not found FAILED; ambiguous (or no probe at all)
    stays UNKNOWN and is flagged for a person, once. A probe that ran on a
    redacted payload never moves anything: its match can't be trusted.
    """
    if row.status is not Status.UNKNOWN:
        return "unchanged"
    flaggable = check.skipped == "no_probe" or check.on_redacted_payload
    if check.result is None and not flaggable:
        return "unchanged"
    hold = await acquire(
        store, SystemClock(), row.action_id, (), ttl=_LEASE_TTL_SECONDS, wait=0
    )
    if isinstance(hold, str):
        return "busy"
    try:
        current = await store.get(row.action_id)
        if current.status is not Status.UNKNOWN:
            return "unchanged"
        if waiting_for_a_person(current, await store.events(row.action_id)):
            return "needs_human"
        if check.on_redacted_payload:
            await _flag(store, row.action_id, REDACTED_PAYLOAD_REASON)
            return "needs_human"
        if check.result is None:
            await _flag(store, row.action_id, "no probe declared")
            return "needs_human"
        return await _move(store, current, check.result, hold.owner)
    finally:
        await hold.release()


async def _move(
    store: LedgerStore, row: ActionRow, result: ProbeResult, owner: str
) -> ApplyOutcome:
    spec_fields = _sensitive_fields(row.action_type)
    evidence = redact(_result_data(result, tagged=False), spec_fields)
    if result.kind == "ambiguous":
        patch = ActionPatch(external_ref=result.external_ref, evidence=evidence)
        await apply_trigger(
            store, row.action_id, Status.UNKNOWN, Trigger.PROBE_AMBIGUOUS, patch, owner
        )
        await _flag(store, row.action_id, "probe was ambiguous")
        return "needs_human"
    patch = ActionPatch(
        external_ref=result.external_ref, evidence=evidence, resolved_by="probe"
    )
    trigger = Trigger.PROBE_FOUND if result.kind == "found" else Trigger.PROBE_NOT_FOUND
    moved = await apply_trigger(
        store, row.action_id, Status.UNKNOWN, trigger, patch, owner
    )
    return "committed" if moved.status is Status.COMMITTED else "failed"


async def _flag(store: LedgerStore, action_id: str, reason: str) -> None:
    await store.append_event(
        NewEvent(
            action_id=action_id,
            type=EventType.NEEDS_HUMAN,
            data=redact({"reason": reason, "source": SOURCE}, ()),
        )
    )


def _context(row: ActionRow) -> Context:
    return Context(
        action_id=row.action_id,
        attempt=row.attempts,
        created_at=row.created_at,
        last_attempt_at=None,
        bucket=None,
        window=(row.created_at, datetime.now(UTC)),
    )


def _result_data(result: ProbeResult, *, tagged: bool = True) -> dict[str, object]:
    data: dict[str, object] = {
        "kind": result.kind,
        "external_ref": result.external_ref,
        "evidence": to_jsonable_python(
            result.evidence, fallback=lambda item: f"<{type(item).__name__}>"
        ),
    }
    if tagged:
        data["source"] = SOURCE
    return data


def _error_data(error: Exception, call: Call, spec: ActionSpec) -> dict[str, object]:
    known = sensitive_values(call.payload, spec.sensitive_fields)
    message = redact_text(describe_error(error), known)
    return {
        "error_type": type(error).__name__,
        "message": message.value,
        "source": SOURCE,
    }


async def _record(
    store: LedgerStore, action_id: str, spec: ActionSpec, data: dict[str, object]
) -> None:
    await store.append_event(
        NewEvent(
            action_id=action_id,
            type=EventType.PROBE_RUN,
            data=redact(data, spec.sensitive_fields),
        )
    )


def _sensitive_fields(action_type: str) -> tuple[str, ...]:
    actions = declared_actions(action_type)
    return actions[0].spec.sensitive_fields if actions else ()


def _has_redacted_values(value: object) -> bool:
    if isinstance(value, str):
        return REDACTED in value
    if isinstance(value, Mapping):
        return any(_has_redacted_values(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_redacted_values(item) for item in value)
    return False
