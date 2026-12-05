"""Enforce mode: check before acting, act once, and resolve unclear outcomes (§9)."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Generic, TypeVar

from pydantic_core import to_jsonable_python

from oncer.core.clock import Clock
from oncer.core.context import Context
from oncer.core.errors import LeaseLostError, StatusConflictError
from oncer.core.failures import classify_error
from oncer.core.leases import acquire
from oncer.core.ledger import apply_trigger, new_intent, reconcile_payload
from oncer.core.models import ActionPatch, ActionRow, EventType, Mode, NewEvent
from oncer.core.payload import Call
from oncer.core.redact import (
    RedactedJson,
    RedactedText,
    redact,
    redact_text,
    sensitive_values,
)
from oncer.core.results import AgentMessages, OncerResult, ProbeResult, ResultReason
from oncer.core.spec import ActionSpec
from oncer.core.status import Status, Trigger
from oncer.store.base import LedgerStore

T = TypeVar("T")

ExecuteFunction = Callable[[Context], Awaitable[T]]

logger = logging.getLogger("oncer")


@dataclass
class Executor(Generic[T]):
    """Runs one call of one action in enforce mode."""

    store: LedgerStore
    clock: Clock
    messages: AgentMessages
    spec: ActionSpec
    call: Call
    execute: ExecuteFunction[T]
    # Set once the lease is held; every status write is fenced with it.
    _owner: str | None = field(default=None, init=False)

    async def run(self) -> OncerResult[T]:
        """Run the action at most once and report what really happened."""
        keys = await self.spec.business_keys(self.call)
        new = new_intent(
            action_type=self.spec.action_type,
            connector=self.spec.connector,
            keys=keys,
            payload=self.call.payload,
            mode=Mode.ENFORCE,
            sensitive_fields=self.spec.sensitive_fields,
            bucket=self.spec.bucket_at(self.clock.now()),
            store_payload=self.spec.store_payload,
        )
        shared_keys = await self.spec.shared_lease_keys(self.call)
        row = await self.store.get_or_create(new)
        if row.status is not Status.FAILED:
            # Raises on a conflicting payload; writes nothing.
            await reconcile_payload(self.store, row, new)
        if row.status is Status.COMMITTED:
            return self._report(row)
        hold = await acquire(
            self.store,
            self.clock,
            row.action_id,
            shared_keys,
            ttl=self.spec.lease_ttl,
            wait=self.spec.lease_wait,
        )
        if hold == "action_busy":
            return self._result(row, Status.UNKNOWN, self.messages.in_progress)
        if hold == "shared_busy":
            return await self._busy(row, shared_keys)
        self._owner = hold.owner
        try:
            row = await self.store.get(row.action_id)
            row = await reconcile_payload(self.store, row, new, owner=hold.owner)
            return await self._continue_from(row)
        except (StatusConflictError, LeaseLostError):
            # Another worker moved the action first; report what it did, don't fight.
            return self._report(await self.store.get(row.action_id))
        finally:
            await hold.release()

    async def _continue_from(self, row: ActionRow) -> OncerResult[T]:
        # Never IN_FLIGHT here: taking the lease moves an orphaned row to UNKNOWN.
        if row.status is Status.COMMITTED:
            return self._report(row)
        retries = self.spec.auto_retry_after_not_found
        if row.status is Status.UNKNOWN:
            return await self._resolve_unknown(row, retries)
        return await self._attempt(row, retries)

    async def _busy(
        self, row: ActionRow, shared_keys: tuple[str, ...]
    ) -> OncerResult[T]:
        """A shared resource stayed busy: nothing ran, the row is untouched."""
        busy = {
            "shared_keys": list(shared_keys),
            "waited_seconds": self.spec.lease_wait,
        }
        await self._event(row, EventType.RESOURCE_BUSY, busy)
        return self._result(
            row,
            Status.FAILED,
            self.messages.busy,
            reason="busy",
            retryable=True,
        )

    async def _attempt(self, row: ActionRow, retries_left: int) -> OncerResult[T]:
        if self.spec.probe is not None:
            guarded = await self._guard(row)
            if guarded is not None:
                return guarded
        trigger = (
            Trigger.EXECUTE_STARTED
            if row.status is Status.PENDING
            else Trigger.RETRY_STARTED
        )
        # Fenced: confirms we still hold the lease just before calling out.
        row = await self._apply(
            row, row.status, trigger, ActionPatch(increment_attempts=True)
        )
        await self._event(row, EventType.ATTEMPT_STARTED, {"attempt": row.attempts})
        try:
            value = await self.execute(await self._context(row))
        except BaseException as error:
            return await self._after_error(row, error, retries_left)
        return await self._after_success(row, value)

    async def _guard(self, row: ActionRow) -> OncerResult[T] | None:
        """Check before acting; return a result if the action must not run."""
        try:
            probe = await self.spec.run_probe(self.call, await self._context(row))
        except Exception as error:
            # The status never changes on a probe error; the next run probes again.
            _log_probe_error(row, error)
            await self._event(row, EventType.GUARD_CHECKED, self._error_data(error))
            return self._result(row, Status.UNKNOWN, self.messages.unknown)
        await self._event(row, EventType.GUARD_CHECKED, self._probe_data(probe))
        if probe.kind == "found":
            patch = self._probe_patch(probe, resolved_by="probe")
            return self._report(
                await self._apply(row, row.status, Trigger.GUARD_FOUND, patch)
            )
        if probe.kind == "ambiguous":
            patch = self._probe_patch(probe)
            row = await self._apply(row, row.status, Trigger.GUARD_AMBIGUOUS, patch)
            return await self._needs_human(row, "guard probe was ambiguous")
        return None

    async def _after_success(self, row: ActionRow, value: T) -> OncerResult[T]:
        external_ref, ref_error = self._external_ref(value)
        evidence, evidence_error = self._result_evidence(value)
        data: dict[str, object] = {"attempt": row.attempts}
        if ref_error is not None:
            data["external_ref_error"] = ref_error
        if evidence_error is not None:
            data["result_evidence_error"] = evidence_error
        await self._event(row, EventType.ATTEMPT_SUCCEEDED, data)
        patch = ActionPatch(
            external_ref=external_ref, evidence=evidence, resolved_by="response"
        )
        try:
            row = await self._apply(
                row, Status.IN_FLIGHT, Trigger.RESPONSE_SUCCEEDED, patch
            )
        except LeaseLostError:
            # Another worker took over; its writes stand. The probe confirms ours.
            late = {"outcome": "succeeded", "external_ref": external_ref}
            await self._event(row, EventType.LEASE_LOST, late)
            raise
        return self._result(row, Status.COMMITTED, self.messages.committed, value)

    async def _after_error(
        self, row: ActionRow, error: BaseException, retries_left: int
    ) -> OncerResult[T]:
        verdict = classify_error(error, self.spec.classify_error)
        data = {**self._error_data(error), "classification": verdict}
        await self._event(row, EventType.ATTEMPT_ERRORED, data)
        patch = ActionPatch(last_error=self._redacted_error(error))
        trigger = (
            Trigger.RESPONSE_FAILED
            if verdict == "definitive"
            else Trigger.RESPONSE_UNCLEAR
        )
        try:
            row = await self._apply(row, Status.IN_FLIGHT, trigger, patch)
        except LeaseLostError:
            late = {"outcome": "errored", **data}
            await self._event(row, EventType.LEASE_LOST, late)
            if not isinstance(error, Exception):
                raise error from None
            raise
        if not isinstance(error, Exception):
            # Cancellation or interrupt: the outcome is recorded; let it go.
            raise error
        if verdict == "definitive":
            return self._report(row)
        return await self._resolve_unknown(row, retries_left)

    async def _resolve_unknown(
        self, row: ActionRow, retries_left: int
    ) -> OncerResult[T]:
        if self.spec.probe is None:
            return await self._needs_human(row, "no probe declared")
        await self._wait_for_visibility(row)
        try:
            probe = await self.spec.run_probe(self.call, await self._context(row))
        except Exception as error:
            _log_probe_error(row, error)
            await self._event(row, EventType.PROBE_RUN, self._error_data(error))
            return self._report(row)
        await self._event(row, EventType.PROBE_RUN, self._probe_data(probe))
        if probe.kind == "found":
            patch = self._probe_patch(probe, resolved_by="probe")
            return self._report(
                await self._apply(row, Status.UNKNOWN, Trigger.PROBE_FOUND, patch)
            )
        if probe.kind == "ambiguous":
            patch = self._probe_patch(probe)
            row = await self._apply(row, Status.UNKNOWN, Trigger.PROBE_AMBIGUOUS, patch)
            return await self._needs_human(row, "probe was ambiguous")
        patch = self._probe_patch(probe, resolved_by="probe")
        row = await self._apply(row, Status.UNKNOWN, Trigger.PROBE_NOT_FOUND, patch)
        if retries_left > 0:
            return await self._attempt(row, retries_left - 1)
        return self._report(row)

    async def _apply(
        self,
        row: ActionRow,
        expected: Status,
        trigger: Trigger,
        patch: ActionPatch,
    ) -> ActionRow:
        return await apply_trigger(
            self.store, row.action_id, expected, trigger, patch, owner=self._owner
        )

    async def _wait_for_visibility(self, row: ActionRow) -> None:
        """Don't trust not_found until visibility_delay has passed since the attempt."""
        last_attempt = await self._last_attempt_at(row)
        if last_attempt is None:
            return
        elapsed = (self.clock.now() - last_attempt).total_seconds()
        remaining = self.spec.visibility_delay - elapsed
        if remaining > 0:
            await self.clock.sleep(remaining)

    async def _last_attempt_at(self, row: ActionRow) -> datetime | None:
        events = await self.store.events(row.action_id)
        attempts = [e.at for e in events if e.type is EventType.ATTEMPT_STARTED]
        return attempts[-1] if attempts else None

    async def _context(self, row: ActionRow) -> Context:
        now = self.clock.now()
        return Context(
            action_id=row.action_id,
            attempt=row.attempts,
            created_at=row.created_at,
            last_attempt_at=await self._last_attempt_at(row),
            bucket=self.spec.bucket_at(row.created_at),
            window=(row.created_at, now),
        )

    def _report(self, row: ActionRow) -> OncerResult[T]:
        """A result built from the stored row only (no value: it is never stored)."""
        if row.status is Status.COMMITTED:
            return self._result(row, Status.COMMITTED, self.messages.committed)
        if row.status is Status.FAILED:
            return self._result(row, Status.FAILED, self.messages.failed)
        if row.status is Status.IN_FLIGHT:
            return self._result(row, Status.UNKNOWN, self.messages.in_progress)
        return self._result(row, Status.UNKNOWN, self.messages.unknown)

    def _result(
        self,
        row: ActionRow,
        status: Status,
        message: str,
        value: T | None = None,
        *,
        reason: ResultReason | None = None,
        retryable: bool = False,
        needs_human: bool = False,
    ) -> OncerResult[T]:
        return OncerResult[T](
            action_id=row.action_id,
            status=status,
            value=value,
            external_ref=row.external_ref,
            evidence=row.evidence,
            agent_message=message,
            attempts=row.attempts,
            reason=reason,
            retryable=retryable,
            needs_human=needs_human,
            sensitive_fields=self.spec.sensitive_fields,
        )

    async def _needs_human(self, row: ActionRow, reason: str) -> OncerResult[T]:
        """Record that only a person can settle this UNKNOWN, and say so."""
        await self._event(row, EventType.NEEDS_HUMAN, {"reason": reason})
        return self._result(
            row, Status.UNKNOWN, self.messages.needs_human, needs_human=True
        )

    async def _event(self, row: ActionRow, event_type: EventType, data: object) -> None:
        await self.store.append_event(
            NewEvent(
                action_id=row.action_id,
                type=event_type,
                data=redact(data, self.spec.sensitive_fields),
            )
        )

    def _probe_data(self, probe: ProbeResult) -> dict[str, object]:
        return {
            "kind": probe.kind,
            "external_ref": probe.external_ref,
            "evidence": self._jsonable(probe.evidence),
        }

    def _probe_patch(
        self, probe: ProbeResult, resolved_by: str | None = None
    ) -> ActionPatch:
        evidence = redact(self._probe_data(probe), self.spec.sensitive_fields)
        return ActionPatch(
            external_ref=probe.external_ref, evidence=evidence, resolved_by=resolved_by
        )

    def _error_data(self, error: BaseException) -> dict[str, object]:
        return {
            "error_type": type(error).__name__,
            "message": self._redacted_error(error).value,
        }

    def _redacted_error(self, error: BaseException) -> RedactedText:
        known = sensitive_values(self.call.payload, self.spec.sensitive_fields)
        return redact_text(f"{type(error).__name__}: {error}", known)

    def _external_ref(self, value: T) -> tuple[str | None, str | None]:
        if self.spec.external_ref is None:
            return None, None
        try:
            ref = self.spec.external_ref(value)
        except Exception as error:
            # The call succeeded; a broken extractor must not hide that.
            logger.warning("oncer: external_ref raised %s", type(error).__name__)
            return None, type(error).__name__
        return (None if ref is None else str(ref)), None

    def _result_evidence(self, value: T) -> tuple[RedactedJson | None, str | None]:
        if self.spec.result_evidence is None:
            return None, None
        try:
            kept = self._jsonable(self.spec.result_evidence(value))
        except Exception as error:
            # The call succeeded; a broken extractor must not hide that.
            logger.warning("oncer: result_evidence raised %s", type(error).__name__)
            return None, type(error).__name__
        return redact(kept, self.spec.sensitive_fields), None

    @staticmethod
    def _jsonable(value: object) -> object:
        return to_jsonable_python(
            value, fallback=lambda item: f"<{type(item).__name__}>"
        )


def _log_probe_error(row: ActionRow, error: BaseException) -> None:
    # Type only: exception messages may echo payload values. The redacted message
    # is in the action's events.
    logger.warning(
        "oncer: the probe for %s raised %s (details in its events); the result is"
        " UNKNOWN and the next run probes again",
        row.action_id,
        type(error).__name__,
    )
