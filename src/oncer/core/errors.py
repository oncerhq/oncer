"""Exceptions raised by Oncer."""


class OncerError(Exception):
    """Base class for every error Oncer raises."""


class IllegalTransitionError(OncerError):
    """A status change is not allowed by the status machine."""


class StatusConflictError(OncerError):
    """The action's status changed underneath us (another worker got there first)."""


class ActionNotFoundError(OncerError):
    """No ledger row exists for the given action ID."""


class PayloadConflictError(OncerError):
    """The same action ID arrived with a different payload."""


class InvalidBusinessKeysError(OncerError):
    """Declared business keys cannot be used to derive an action ID."""


class UnserialisablePayloadError(OncerError):
    """An action's arguments can't be turned into JSON for hashing."""


class LeaseLostError(OncerError):
    """A worker tried to write after losing its lease; its write was rejected."""


class InvalidLeaseKeysError(OncerError):
    """Declared shared lease keys cannot be used."""


class ActionBusyError(OncerError):
    """Another worker holds the action right now; try again once it finishes."""


class ShadowModeError(OncerError):
    """No longer raised: `action.run()` works in shadow mode. Kept so imports work."""
