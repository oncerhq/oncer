"""Errors raised by ledger stores."""


class StoreError(Exception):
    """A ledger store could not be opened or used safely."""


class MigrationError(StoreError):
    """Schema migrations could not be loaded or applied."""
