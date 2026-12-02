"""Errors raised by ledger stores."""

from oncer.core.errors import OncerError


class StoreError(OncerError):
    """A ledger store could not be opened or used safely."""


class MigrationError(StoreError):
    """Schema migrations could not be loaded or applied."""
