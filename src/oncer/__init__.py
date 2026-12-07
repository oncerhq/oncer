"""Oncer: find out whether an AI agent's write actually happened, before a retry."""

from oncer import sync
from oncer.action import Action, action, wrap
from oncer.config import configure
from oncer.core.context import Context
from oncer.core.errors import (
    ActionBusyError,
    ActionNotFoundError,
    IllegalTransitionError,
    InvalidBusinessKeysError,
    InvalidLeaseKeysError,
    LeaseLostError,
    OncerError,
    PayloadConflictError,
    ShadowModeError,
    StatusConflictError,
    UnserialisablePayloadError,
)
from oncer.core.failures import DefinitiveFailure, classify_http_status
from oncer.core.models import Mode
from oncer.core.recovery import recover
from oncer.core.resolution import resolve
from oncer.core.results import AgentMessages, OncerResult, ProbeResult
from oncer.core.status import Status

__version__ = "0.1.0rc2"

__all__ = [
    "Action",
    "ActionBusyError",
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
    "ShadowModeError",
    "Status",
    "StatusConflictError",
    "UnserialisablePayloadError",
    "action",
    "classify_http_status",
    "configure",
    "recover",
    "resolve",
    "sync",
    "wrap",
]
