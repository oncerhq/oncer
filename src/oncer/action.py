"""Declaring actions: the `@oncer.action` decorator and `oncer.wrap`."""

import asyncio
import functools
import inspect
import weakref
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, Generic, Required, TypedDict, TypeVar, cast, overload

from typing_extensions import Unpack

from oncer.config import current_messages, current_mode, current_store
from oncer.core.clock import SystemClock
from oncer.core.context import Context
from oncer.core.executor import Executor
from oncer.core.failures import ErrorClassifier
from oncer.core.ids import TimeBucket
from oncer.core.models import Mode
from oncer.core.payload import Call, bind_call, call_signature, takes_context
from oncer.core.results import OncerResult
from oncer.core.shadow import run_shadow, run_shadow_outcome
from oncer.core.spec import (
    ActionSpec,
    BucketFunction,
    ExternalRefFunction,
    KeysFunction,
    LeaseKeysFunction,
    ProbeFunction,
    Reversibility,
)
from oncer.core.status import Status
from oncer.store.base import LedgerStore
from oncer.sync import run_blocking

R = TypeVar("R")


class Action(Generic[R]):
    """A function wrapped by Oncer. Call it (await it) like the original.

    Enforce mode returns an OncerResult; shadow mode returns exactly what the
    function returns, or raises what it raises. `.run()` returns an OncerResult
    in both modes.
    """

    # Copied from the wrapped function by functools.update_wrapper.
    __name__: str
    __qualname__: str
    __wrapped__: Callable[..., object]

    def __init__(
        self,
        function: Callable[..., object],
        spec: ActionSpec,
        mode: Mode | None,
        store: LedgerStore | None,
    ) -> None:
        self._function = function
        self._spec = spec
        self._mode = mode
        self._store = store
        self._takes_context = takes_context(function)
        self._signature = call_signature(function)
        functools.update_wrapper(self, function)
        _register(self)

    @property
    def spec(self) -> ActionSpec:
        """The action's declared configuration."""
        return self._spec

    async def __call__(self, *args: object, **kwargs: object) -> R | OncerResult[R]:
        call = bind_call(self._signature, args, kwargs)
        if self._mode_now() is Mode.SHADOW:
            return await run_shadow(
                store_factory=self._get_store,
                clock=SystemClock(),
                spec=self._spec,
                call=call,
                invoke=lambda ctx: self._invoke(call, ctx),
            )
        return await self._enforce(call)

    async def run(self, *args: object, **kwargs: object) -> OncerResult[R]:
        """Run the action and return the OncerResult, typed without narrowing.

        In shadow mode the function is called exactly as a direct call would call
        it: a COMMITTED result with `shadow=True` wraps its return value, and an
        exception it raises reaches the caller unchanged.

        Example:
            result = await create_contact.run(contact)  # OncerResult[dict]
        """
        call = bind_call(self._signature, args, kwargs)
        if self._mode_now() is Mode.SHADOW:
            return await self._shadow(call)
        return await self._enforce(call)

    def _mode_now(self) -> Mode:
        return self._mode or current_mode()

    async def _enforce(self, call: Call) -> OncerResult[R]:
        executor = Executor[R](
            store=await self._get_store(),
            clock=SystemClock(),
            messages=current_messages(),
            spec=self._spec,
            call=call,
            execute=lambda ctx: self._invoke(call, ctx),
        )
        return await executor.run()

    async def _shadow(self, call: Call) -> OncerResult[R]:
        outcome = await run_shadow_outcome(
            store_factory=self._get_store,
            clock=SystemClock(),
            spec=self._spec,
            call=call,
            invoke=lambda ctx: self._invoke(call, ctx),
        )
        evidence = outcome.success.evidence
        return OncerResult[R](
            action_id=outcome.action_id,
            status=Status.COMMITTED,
            value=outcome.value,
            external_ref=outcome.success.external_ref,
            evidence=None if evidence is None else evidence.value,
            agent_message=current_messages().committed,
            attempts=1,  # shadow mode calls the function once, never retrying
            shadow=True,
            sensitive_fields=self._spec.sensitive_fields,
        )

    def run_sync(self, *args: object, **kwargs: object) -> OncerResult[R]:
        """`.run()` from plain (non-async) code."""
        return run_blocking(self.run(*args, **kwargs))

    async def _get_store(self) -> LedgerStore:
        return self._store or await current_store()

    async def _invoke(self, call: Call, ctx: Context | None) -> R:
        kwargs = dict(call.kwargs)
        if self._takes_context:
            kwargs["ctx"] = ctx
        outcome: object
        if inspect.iscoroutinefunction(self._function):
            outcome = await self._function(*call.args, **kwargs)
        else:
            # Sync functions run in a thread so they don't block the event loop.
            outcome = await asyncio.to_thread(self._function, *call.args, **kwargs)
            if inspect.isawaitable(outcome):
                outcome = await outcome
        # The overloads of wrap() tie R to the function's (awaited) return type.
        return cast(R, outcome)


# Weak, so actions made in a loop or a test don't live forever. `oncer shadow-report
# --probe` imports the user's modules and finds each action's probe here.
# Any: the registry holds actions of every return type.
_declared: dict[str, list["weakref.ref[Action[Any]]"]] = {}


def _register(action: "Action[Any]") -> None:
    # Any: see _declared.
    refs = _declared.setdefault(action.spec.action_type, [])
    refs[:] = [ref for ref in refs if ref() is not None]
    refs.append(weakref.ref(action))


def declared_actions(action_type: str) -> list["Action[Any]"]:
    """Live actions declared with `action_type`, in declaration order."""
    # Any: see _declared.
    refs = _declared.get(action_type, [])
    return [action for ref in refs if (action := ref()) is not None]


class ActionOptions(TypedDict, total=False):
    """Options shared by `@oncer.action(...)` and `oncer.wrap(...)`."""

    type: Required[str]
    keys: Required[KeysFunction]
    probe: ProbeFunction | None
    external_ref: ExternalRefFunction | None
    classify_error: ErrorClassifier | None
    connector: str | None
    time_bucket: TimeBucket | BucketFunction | None
    visibility_delay: float
    reversibility: Reversibility
    requires_approval: bool
    mode: Mode | str | None
    sensitive_fields: Iterable[str]
    store_payload: bool
    auto_retry_after_not_found: int
    lease_keys: LeaseKeysFunction | None
    lease_ttl: float
    lease_wait: float
    store: LedgerStore | None


class ActionDecorator:
    """What `@oncer.action(...)` returns: applies the options to a function."""

    def __init__(self, options: ActionOptions) -> None:
        self._options = options

    @overload
    def __call__(self, function: Callable[..., Awaitable[R]]) -> Action[R]: ...

    @overload
    def __call__(self, function: Callable[..., R]) -> Action[R]: ...

    # Any: the overloads above carry the real types; this body serves both.
    def __call__(self, function: Callable[..., Any]) -> Action[Any]:
        return wrap(function, **self._options)


def action(**options: Unpack[ActionOptions]) -> ActionDecorator:
    """Decorate a function so each business intent runs once, with its outcome checked.

    Example:
        @oncer.action(type="crm.create_contact", keys=lambda c: {"email": c.email})
        async def create_contact(c: Contact) -> dict: ...
    """
    _validate(options)
    return ActionDecorator(options)


@overload
def wrap(
    function: Callable[..., Awaitable[R]], **options: Unpack[ActionOptions]
) -> Action[R]: ...


@overload
def wrap(function: Callable[..., R], **options: Unpack[ActionOptions]) -> Action[R]: ...


# Any: the overloads above carry the real types; this body serves both.
def wrap(function: Callable[..., Any], **options: Unpack[ActionOptions]) -> Action[Any]:
    """Wrap an existing function without a decorator; same options as `action`."""
    _validate(options)
    action_type = options["type"]
    spec = ActionSpec(
        action_type=action_type,
        connector=options.get("connector") or action_type.split(".", 1)[0],
        keys=options["keys"],
        probe=options.get("probe"),
        external_ref=options.get("external_ref"),
        classify_error=options.get("classify_error"),
        time_bucket=options.get("time_bucket"),
        visibility_delay=options.get("visibility_delay", 5.0),
        sensitive_fields=tuple(options.get("sensitive_fields", ())),
        store_payload=options.get("store_payload", False),
        auto_retry_after_not_found=options.get("auto_retry_after_not_found", 2),
        reversibility=options.get("reversibility", "reversible"),
        lease_keys=options.get("lease_keys"),
        lease_ttl=options.get("lease_ttl", 30.0),
        lease_wait=options.get("lease_wait", 10.0),
    )
    mode = options.get("mode")
    return Action(
        function, spec, None if mode is None else Mode(mode), options.get("store")
    )


def _validate(options: ActionOptions) -> None:
    if options.get("requires_approval", False):
        raise NotImplementedError("approval gates arrive in v0.2")
    if isinstance(options.get("sensitive_fields"), str):
        raise TypeError("sensitive_fields must be a list of names, not a string")
    if "type" not in options or "keys" not in options:
        raise TypeError("an action needs type= and keys=")
