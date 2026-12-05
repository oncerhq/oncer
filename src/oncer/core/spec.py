"""The declared, validated configuration of one guarded action."""

import inspect
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, TypeVar

from oncer.core.context import Context
from oncer.core.errors import InvalidLeaseKeysError
from oncer.core.failures import ErrorClassifier
from oncer.core.ids import TimeBucket, derive_lease_key, time_bucket
from oncer.core.payload import CONTEXT_PARAMETER, Call, takes_context
from oncer.core.results import ProbeResult

T = TypeVar("T")

Reversibility = Literal["reversible", "compensatable", "irreversible"]

KeysFunction = Callable[..., Mapping[str, object] | Awaitable[Mapping[str, object]]]
ProbeFunction = Callable[..., ProbeResult | Awaitable[ProbeResult]]
# Any: it receives the wrapped function's return value, whose type the options lack.
ExternalRefFunction = Callable[[Any], str | None]
# Any: as above, it receives the wrapped function's return value.
ResultEvidenceFunction = Callable[[Any], object]
BucketFunction = Callable[[datetime], str]
LeaseKeysFunction = Callable[..., Iterable[str] | Awaitable[Iterable[str]]]


@dataclass(frozen=True)
class ActionSpec:
    """Everything the executor needs to know about an action, minus the function."""

    action_type: str
    connector: str
    keys: KeysFunction
    probe: ProbeFunction | None = None
    external_ref: ExternalRefFunction | None = None
    classify_error: ErrorClassifier | None = None
    time_bucket: TimeBucket | BucketFunction | None = None
    visibility_delay: float = 5.0
    sensitive_fields: tuple[str, ...] = ()
    store_payload: bool = False
    auto_retry_after_not_found: int = 2
    reversibility: Reversibility = "reversible"
    lease_keys: LeaseKeysFunction | None = None
    lease_ttl: float = 30.0
    lease_wait: float = 10.0
    result_evidence: ResultEvidenceFunction | None = None
    """Internal (not a `wrap` option): what of a successful value to keep, redacted,
    as the row's evidence. Used by the MCP proxy's opt-in `store_result`."""

    def __post_init__(self) -> None:
        if not self.action_type or not self.connector:
            raise ValueError("type and connector must not be empty")
        if self.visibility_delay < 0:
            raise ValueError("visibility_delay must be >= 0")
        if self.auto_retry_after_not_found < 0:
            raise ValueError("auto_retry_after_not_found must be >= 0")
        if self.lease_ttl <= 0:
            raise ValueError("lease_ttl must be > 0")
        if self.lease_wait < 0:
            raise ValueError("lease_wait must be >= 0")
        if self.reversibility not in ("reversible", "compensatable", "irreversible"):
            raise ValueError(f"unknown reversibility: {self.reversibility!r}")

    def bucket_at(self, moment: datetime) -> str | None:
        """The time bucket for an action recorded at `moment`, if any."""
        if self.time_bucket is None:
            return None
        if callable(self.time_bucket):
            bucket = self.time_bucket(moment)
            if not isinstance(bucket, str) or not bucket.strip():
                raise ValueError("a time_bucket function must return non-blank text")
            return bucket
        return time_bucket(self.time_bucket, moment)

    async def business_keys(self, call: Call) -> Mapping[str, object]:
        """Run the declared `keys` function on the call's arguments."""
        return await resolve(self.keys(*call.args, **call.kwargs))

    async def shared_lease_keys(self, call: Call) -> tuple[str, ...]:
        """The hashed shared-resource lease keys for this call, sorted and unique."""
        if self.lease_keys is None:
            return ()
        raw = await resolve(self.lease_keys(*call.args, **call.kwargs))
        if isinstance(raw, str) or not isinstance(raw, Iterable):
            raise InvalidLeaseKeysError("lease_keys must return a list of strings")
        return tuple(sorted({derive_lease_key(key) for key in raw}))

    async def run_probe(self, call: Call, ctx: Context) -> ProbeResult:
        """Run the probe; raise TypeError if it doesn't return a ProbeResult.

        Like the action itself, the probe gets `ctx` only if it declares it.
        """
        if self.probe is None:
            raise ValueError(f"{self.action_type} declares no probe")
        kwargs = dict(call.kwargs)
        if takes_context(self.probe):
            kwargs[CONTEXT_PARAMETER] = ctx
        result = await resolve(self.probe(*call.args, **kwargs))
        if not isinstance(result, ProbeResult):
            raise TypeError(
                f"probe must return ProbeResult, got {type(result).__name__}"
            )
        return result


async def resolve(value: T | Awaitable[T]) -> T:
    """Await `value` if it is awaitable; sync and async callbacks both work."""
    if inspect.isawaitable(value):
        return await value
    return value
