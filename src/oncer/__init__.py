"""Oncer: exactly-once, verified external actions for AI agents."""

from oncer import sync
from oncer.action import Action, action, wrap
from oncer.config import configure
from oncer.core.context import Context
from oncer.core.errors import (
    ActionNotFoundError,
    IllegalTransitionError,
    InvalidBusinessKeysError,
    InvalidLeaseKeysError,
    LeaseLostError,
    OncerError,
    PayloadConflictError,
    StatusConflictError,
    UnserialisablePayloadError,
)
from oncer.core.failures import DefinitiveFailure, classify_http_status
from oncer.core.models import Mode
from oncer.core.recovery import recover
from oncer.core.results import AgentMessages, OncerResult, ProbeResult
from oncer.core.status import Status

__version__ = "0.0.0"

__all__ = [
    "Action",
    "ActionNotFoundError",
    "AgentMessages",
    "Context",
    "DefinitiveFailure",
    "IllegalTransitionError",
    "InvalidBusinessKeysError",
    "InvalidLeaseKeysError",
    "LeaseLostError",
    "Mode",
    "OncerError",
    "OncerResult",
    "PayloadConflictError",
    "ProbeResult",
    "Status",
    "StatusConflictError",
    "UnserialisablePayloadError",
    "action",
    "classify_http_status",
    "configure",
    "recover",
    "sync",
    "wrap",
]
