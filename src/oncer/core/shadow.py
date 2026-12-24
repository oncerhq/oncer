"""Shadow mode: record what Oncer would have done, never change what the caller sees.

Every ledger step here is best-effort. A failure inside Oncer (store down, probe
error, bad keys) is logged and swallowed so the wrapped call still runs one time
and its own result or exception reaches the caller unchanged.
"""

import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Generic, TypeVar

from oncer.core.clock import Clock
from oncer.core.context import Context
from oncer.core.errors import LeaseLostError, PayloadConflictError
from oncer.core.failures import classify_error, describe_error
from oncer.core.ids import derive_action_id
from oncer.core.leases import LeaseHold, acquire
from oncer.core.ledger import apply_trigger, new_intent, reconcile_payload
from oncer.core.models import (
    ActionPatch,
    ActionRow,
    EventType,
    Mode,
    NewAction,
    NewEvent,
    NewShadowIssue,
    ShadowIssueType,
)
from oncer.core.payload import Call
from oncer.core.redact import RedactedText, redact, redact_text, sensitive_values
from oncer.core.spec import ActionSpec
from oncer.core.status import Status, Trigger
from oncer.core.success import SuccessRecord, read_success
from oncer.store.base import LedgerStore

T = TypeVar("T")

logger = logging.getLogger("oncer")

StoreFactory = Callable[[], Awaitable[LedgerStore]]
InvokeFunction = Callable[[Context], Awaitable[T]]
UNKEYED_PREFIX = "unkeyed_"


@dataclass
class _Recorder:
    """Ledger state for one shadow call. No method raises."""

    clock: Clock
    spec: ActionSpec
    call: Call
    action_id: str | None = None
    bucket: str | None = None
    store: LedgerStore | None = None
    row: ActionRow | None = None
    attempted: bool = False
    keys_valid: bool = True
    findings: list[str] = field(default_factory=list)
    hold: LeaseHold | None = None

    async def prepare(self, store_factory: StoreFactory) -> None:
        try:
            keys = await self.spec.business_keys(self.call)
            self.bucket = self.spec.bucket_at(self.clock.now())
            self.action_id = derive_action_id(self.spec.action_type, keys, self.bucket)
        except Exception as error:
            self.keys_valid = False
            _log("deriving the action ID (ctx gets a placeholder ID)", error, None)
            await self._record_invalid_keys(store_factory, error)
            return
        try:
            self.store = await store_factory()
            new = new_intent(
                action_type=self.spec.action_type,
                connector=self.spec.connector,
                keys=keys,
                payload=self.call.payload,
                mode=Mode.SHADOW,
                sensitive_fields=self.spec.sensitive_fields,
                bucket=self.bucket,
                store_payload=self.spec.store_payload,
            )
            self.row = await self.store.get_or_create(new)
            if self.row.status is Status.COMMITTED:
                await self._reconcile(self.store, new)
                await self._finding("would_block_duplicate")
                return
            if await self._take_leases(self.store, self.action_id):
                self.row = await self.store.get(self.action_id)
                await self._reconcile(self.store, new)
                await self._check_before_acting(self.store, self.row)
        except Exception as error:
            _log("recording the intent", error, self.action_id)

    async def _take_leases(self, store: LedgerStore, action_id: str) -> bool:
        """Try the leases once, never waiting: shadow mode must not slow the caller."""
        try:
            shared_keys = await self.spec.shared_lease_keys(self.call)
        except Exception as error:
            _log("reading the lease keys", error, action_id)
            shared_keys = ()
        hold = await acquire(
            store,
            self.clock,
            action_id,
            shared_keys,
            ttl=self.spec.lease_ttl,
            wait=0,
        )
        if hold == "action_busy":
            await self._finding("would_report_in_progress")
            return False
        if hold == "shared_busy":
            await self._finding("would_wait_for_lease")
            return False
        self.hold = hold
        return True

    async def release(self) -> None:
        if self.hold is not None:
            await self.hold.release()

    async def _record_invalid_keys(
        self, store_factory: StoreFactory, error: Exception
    ) -> None:
        try:
            store = await store_factory()
            await store.record_shadow_issue(
                NewShadowIssue(
                    action_type=self.spec.action_type,
                    connector=self.spec.connector,
                    issue=ShadowIssueType.INVALID_BUSINESS_KEYS,
                    error_type=type(error).__name__,
                )
            )
        except Exception as store_error:
            _log("recording the invalid-keys issue", store_error, None)

    async def _reconcile(self, store: LedgerStore, new: NewAction) -> None:
        if self.row is None:  # pragma: no cover - set before every call
            return
        owner = self.hold.owner if self.hold is not None else None
        try:
            self.row = await reconcile_payload(store, self.row, new, owner=owner)
        except PayloadConflictError:
            await self._finding("would_raise_payload_conflict")

    async def _check_before_acting(self, store: LedgerStore, row: ActionRow) -> None:
        # Never IN_FLIGHT here: taking the lease moves an orphaned row to UNKNOWN.
        if row.status is Status.UNKNOWN:
            await self._finding("would_resolve_unknown_instead_of_executing")
        else:
            await self._guard()
            await self._start_attempt(store, row)

    async def _guard(self) -> None:
        ctx = self.context()
        if self.spec.probe is None or ctx is None:
            return
        try:
            probe = await self.spec.run_probe(self.call, ctx)
        except Exception as error:
            _log("running the guard probe", error, self.action_id)
            await self._finding("guard_probe_failed")
            return
        if probe.kind == "found":
            await self._finding("probe_found_existing")
            await self._finding("would_block_duplicate")
        elif probe.kind == "ambiguous":
            await self._finding("probe_ambiguous")
            await self._finding("would_mark_unknown")

    async def _start_attempt(self, store: LedgerStore, row: ActionRow) -> None:
        trigger = (
            Trigger.EXECUTE_STARTED
            if row.status is Status.PENDING
            else Trigger.RETRY_STARTED
        )
        try:
            self.row = await apply_trigger(
                store,
                row.action_id,
                row.status,
                trigger,
                ActionPatch(increment_attempts=True),
                owner=self._owner(),
            )
            self.attempted = True
            await self._event(
                row.action_id, EventType.ATTEMPT_STARTED, {"attempt": self.row.attempts}
            )
        except Exception as error:
            _log("starting the attempt", error, self.action_id)

    async def after_success(self, success: SuccessRecord) -> None:
        if not self.attempted:
            return
        await self._finish(
            Trigger.RESPONSE_SUCCEEDED,
            EventType.ATTEMPT_SUCCEEDED,
            success.event_data(),
            success=success,
        )

    async def after_error(self, error: BaseException) -> None:
        if not self.attempted:
            return
        verdict = classify_error(error, self.spec.classify_error)
        known = sensitive_values(self.call.payload, self.spec.sensitive_fields)
        message = redact_text(describe_error(error), known)
        if verdict == "ambiguous":
            await self._finding("would_mark_unknown")
        trigger = (
            Trigger.RESPONSE_FAILED
            if verdict == "definitive"
            else Trigger.RESPONSE_UNCLEAR
        )
        data = {
            "error_type": type(error).__name__,
            "message": message.value,
            "classification": verdict,
        }
        await self._finish(trigger, EventType.ATTEMPT_ERRORED, data, message)

    async def _finish(
        self,
        trigger: Trigger,
        event_type: EventType,
        data: Mapping[str, object],
        last_error: RedactedText | None = None,
        *,
        success: SuccessRecord | None = None,
    ) -> None:
        # `attempted` is only set once the store and row exist.
        if self.store is None or self.row is None:  # pragma: no cover
            return
        try:
            await self._event(
                self.row.action_id, event_type, {"attempt": self.row.attempts, **data}
            )
            resolved_by = "response" if trigger is Trigger.RESPONSE_SUCCEEDED else None
            outcome = (
                "succeeded" if trigger is Trigger.RESPONSE_SUCCEEDED else "errored"
            )
            patch = ActionPatch(
                resolved_by=resolved_by,
                last_error=last_error,
                shadow_findings=redact({"findings": self.findings}, ()),
                external_ref=None if success is None else success.external_ref,
                evidence=None if success is None else success.evidence,
            )
            row = self.row
            try:
                self.row = await apply_trigger(
                    self.store,
                    row.action_id,
                    Status.IN_FLIGHT,
                    trigger,
                    patch,
                    owner=self._owner(),
                )
            except LeaseLostError:
                lost = {"outcome": outcome}
                await self._event(row.action_id, EventType.LEASE_LOST, lost)
                raise
        except Exception as error:
            _log("recording the outcome", error, self.action_id)

    def _owner(self) -> str | None:
        return self.hold.owner if self.hold is not None else None

    def context(self) -> Context | None:
        if self.action_id is None:
            return None
        now = self.clock.now()
        created_at: datetime = self.row.created_at if self.row else now
        return Context(
            action_id=self.action_id,
            attempt=self.row.attempts if self.row else 0,
            created_at=created_at,
            last_attempt_at=None,
            bucket=self.bucket,
            window=(created_at, now),
        )

    def placeholder_context(self) -> Context:
        """What the function gets when no action ID exists: never None, never shared."""
        now = self.clock.now()
        # Unique per call, so systems with native idempotency never merge two calls.
        return Context(
            action_id=f"{UNKEYED_PREFIX}{uuid.uuid4().hex}",
            attempt=0,
            created_at=now,
            last_attempt_at=None,
            bucket=None,
            window=(now, now),
            keys_valid=False,
        )

    async def _finding(self, finding: str) -> None:
        if self.action_id is not None:
            await self._finding_for(self.action_id, finding)

    async def _finding_for(self, action_id: str, finding: str) -> None:
        self.findings.append(finding)
        await self._event(action_id, EventType.SHADOW_FINDING, {"finding": finding})

    async def _event(self, action_id: str, event_type: EventType, data: object) -> None:
        if self.store is None:  # pragma: no cover - events follow a recorded intent
            return
        try:
            await self.store.append_event(
                NewEvent(
                    action_id=action_id,
                    type=event_type,
                    data=redact(data, self.spec.sensitive_fields),
                )
            )
        except Exception as error:
            _log("writing an event", error, action_id)


@dataclass(frozen=True)
class ShadowOutcome(Generic[T]):
    """A shadow call that returned: its value, and what Oncer read from it."""

    value: T
    action_id: str
    """The derived action ID, or the call's placeholder ID if the keys were invalid."""
    success: SuccessRecord


async def run_shadow(
    *,
    store_factory: StoreFactory,
    clock: Clock,
    spec: ActionSpec,
    call: Call,
    invoke: InvokeFunction[T],
) -> T:
    """Call `invoke` one time and return its result (or raise its exception)."""
    outcome = await run_shadow_outcome(
        store_factory=store_factory, clock=clock, spec=spec, call=call, invoke=invoke
    )
    return outcome.value


async def run_shadow_outcome(
    *,
    store_factory: StoreFactory,
    clock: Clock,
    spec: ActionSpec,
    call: Call,
    invoke: InvokeFunction[T],
) -> ShadowOutcome[T]:
    """Like `run_shadow`, but also return the action ID and the success record."""
    recorder = _Recorder(clock=clock, spec=spec, call=call)
    await recorder.prepare(store_factory)
    ctx = recorder.context() or recorder.placeholder_context()
    try:
        try:
            value = await invoke(ctx)
        except BaseException as error:
            await recorder.after_error(error)
            raise
        # Only reads `value`: the caller gets it unchanged whatever happens here.
        success = read_success(spec, value)
        await recorder.after_success(success)
        return ShadowOutcome(value, ctx.action_id, success)
    finally:
        await recorder.release()


def _log(stage: str, error: BaseException, action_id: str | None) -> None:
    # Type only: exception messages may echo payload values.
    logger.warning(
        "oncer shadow: %s failed (%s) for %s; the call runs unchanged",
        stage,
        type(error).__name__,
        action_id or "an unrecorded action",
    )
