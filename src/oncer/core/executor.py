"""Enforce mode: check before acting, act once, and resolve unclear outcomes (§9)."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Generic, TypeVar

from pydantic_core import to_jsonable_python

from oncer.core.clock import Clock
from oncer.core.context import Context
from oncer.core.errors import StatusConflictError
from oncer.core.failures import classify_error
from oncer.core.ledger import apply_trigger, record_intent
from oncer.core.models import ActionPatch, ActionRow, EventType, Mode, NewEvent
from oncer.core.payload import Call
from oncer.core.redact import RedactedText, redact, redact_text, sensitive_values
from oncer.core.results import AgentMessages, OncerResult, ProbeResult
from oncer.core.spec import ActionSpec
from oncer.core.status import Status, Trigger
from oncer.store.base import LedgerStore

T = TypeVar("T")

ExecuteFunction = Callable[[Context], Awaitable[T]]

logger = logging.getLogger("oncer")


@dataclass(frozen=True)
class Executor(Generic[T]):
    """Runs one call of one action in enforce mode."""

    store: LedgerStore
    clock: Clock
    messages: AgentMessages
    spec: ActionSpec
    call: Call
    execute: ExecuteFunction[T]

    async def run(self) -> OncerResult[T]:
        """Run the action at most once and report what really happened."""
        keys = await self.spec.business_keys(self.call)
        row = await record_intent(
            self.store,
            action_type=self.spec.action_type,
            connector=self.spec.connector,
            keys=keys,
            payload=self.call.payload,
            mode=Mode.ENFORCE,
            sensitive_fields=self.spec.sensitive_fields,
            bucket=self.spec.bucket_at(self.clock.now()),
            store_payload=self.spec.store_payload,
        )
        try:
            return await self._continue_from(row)
        except StatusConflictError:
            # Another worker moved the action first; report what it did, don't fight.
            return self._report(await self.store.get(row.action_id))

    async def _continue_from(self, row: ActionRow) -> OncerResult[T]:
        if row.status is Status.COMMITTED:
            return self._report(row)
        if row.status is Status.IN_FLIGHT:
            return self._result(row, Status.UNKNOWN, self.messages.in_progress)
        if row.status is Status.UNKNOWN:
            return await self._resolve_unknown(
                row, self.spec.auto_retry_after_not_found
            )
        return await self._attempt(row, self.spec.auto_retry_after_not_found)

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
        row = await apply_trigger(
            self.store,
            row.action_id,
            row.status,
            trigger,
            ActionPatch(increment_attempts=True),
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
            await self._event(row, EventType.GUARD_CHECKED, self._error_data(error))
            return self._result(row, Status.UNKNOWN, self.messages.unknown)
        await self._event(row, EventType.GUARD_CHECKED, self._probe_data(probe))
        if probe.kind == "found":
            row = await apply_trigger(
                self.store,
                row.action_id,
                row.status,
                Trigger.GUARD_FOUND,
                self._probe_patch(probe, resolved_by="probe"),
            )
            return self._report(row)
        if probe.kind == "ambiguous":
            row = await apply_trigger(
                self.store,
                row.action_id,
                row.status,
                Trigger.GUARD_AMBIGUOUS,
                self._probe_patch(probe),
            )
            await self._needs_human(row, "guard probe was ambiguous")
            return self._report(row)
        return None

    async def _after_success(self, row: ActionRow, value: T) -> OncerResult[T]:
        external_ref, ref_error = self._external_ref(value)
        data: dict[str, object] = {"attempt": row.attempts}
        if ref_error is not None:
            data["external_ref_error"] = ref_error
        await self._event(row, EventType.ATTEMPT_SUCCEEDED, data)
        row = await apply_trigger(
            self.store,
            row.action_id,
            Status.IN_FLIGHT,
            Trigger.RESPONSE_SUCCEEDED,
            ActionPatch(external_ref=external_ref, resolved_by="response"),
        )
        return self._result(row, Status.COMMITTED, self.messages.committed, value)

    async def _after_error(
        self, row: ActionRow, error: BaseException, retries_left: int
    ) -> OncerResult[T]:
        verdict = classify_error(error, self.spec.classify_error)
        data = {**self._error_data(error), "classification": verdict}
        await self._event(row, EventType.ATTEMPT_ERRORED, data)
        patch = ActionPatch(last_error=self._redacted_error(error))
        if verdict == "definitive":
            row = await apply_trigger(
                self.store,
                row.action_id,
                Status.IN_FLIGHT,
                Trigger.RESPONSE_FAILED,
                patch,
            )
            return self._report(row)
        row = await apply_trigger(
            self.store, row.action_id, Status.IN_FLIGHT, Trigger.RESPONSE_UNCLEAR, patch
        )
        if not isinstance(error, Exception):
            # Cancellation or interrupt: the outcome is recorded as UNKNOWN; let it go.
            raise error
        return await self._resolve_unknown(row, retries_left)

    async def _resolve_unknown(
        self, row: ActionRow, retries_left: int
    ) -> OncerResult[T]:
        if self.spec.probe is None:
            await self._needs_human(row, "no probe declared")
            return self._report(row)
        await self._wait_for_visibility(row)
        try:
            probe = await self.spec.run_probe(self.call, await self._context(row))
        except Exception as error:
            await self._event(row, EventType.PROBE_RUN, self._error_data(error))
            return self._report(row)
        await self._event(row, EventType.PROBE_RUN, self._probe_data(probe))
        if probe.kind == "found":
            row = await apply_trigger(
                self.store,
                row.action_id,
                Status.UNKNOWN,
                Trigger.PROBE_FOUND,
                self._probe_patch(probe, resolved_by="probe"),
            )
            return self._report(row)
        if probe.kind == "ambiguous":
            row = await apply_trigger(
                self.store,
                row.action_id,
                Status.UNKNOWN,
                Trigger.PROBE_AMBIGUOUS,
                self._probe_patch(probe),
            )
            await self._needs_human(row, "probe was ambiguous")
            return self._report(row)
        row = await apply_trigger(
            self.store,
            row.action_id,
            Status.UNKNOWN,
            Trigger.PROBE_NOT_FOUND,
            self._probe_patch(probe, resolved_by="probe"),
        )
        if retries_left > 0:
            return await self._attempt(row, retries_left - 1)
        return self._report(row)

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
        self, row: ActionRow, status: Status, message: str, value: T | None = None
    ) -> OncerResult[T]:
        return OncerResult[T](
            action_id=row.action_id,
            status=status,
            value=value,
            external_ref=row.external_ref,
            evidence=row.evidence,
            agent_message=message,
            attempts=row.attempts,
            sensitive_fields=self.spec.sensitive_fields,
        )

    async def _needs_human(self, row: ActionRow, reason: str) -> None:
        await self._event(row, EventType.NEEDS_HUMAN, {"reason": reason})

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

    @staticmethod
    def _jsonable(value: object) -> object:
        return to_jsonable_python(
            value, fallback=lambda item: f"<{type(item).__name__}>"
        )
