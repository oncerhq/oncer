"""Crash recovery: actions stuck IN_FLIGHT by a dead worker become UNKNOWN."""

import logging

from oncer.store.base import LedgerStore

logger = logging.getLogger("oncer")


async def recover_store(store: LedgerStore) -> list[str]:
    """Move IN_FLIGHT actions whose lease expired to UNKNOWN; return their IDs.

    Nothing is resolved here: the next run of each action (or `oncer recover`)
    probes it. One log line says how many moved, so recovery is never a surprise.
    """
    recovered = await store.recover_expired()
    if recovered:
        noun = "action" if len(recovered) == 1 else "actions"
        logger.warning("oncer: recovered %d stuck %s", len(recovered), noun)
    return recovered


async def recover(store: LedgerStore | None = None) -> list[str]:
    """Recover stuck actions in `store`, or in the configured store."""
    if store is None:
        from oncer.config import current_store

        store = await current_store()
    return await recover_store(store)
