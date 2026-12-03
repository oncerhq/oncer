"""Holding an action's lease (and shared-resource leases) while working on it."""

import asyncio
import logging
import os
import secrets
from dataclasses import dataclass, field
from typing import Literal

from oncer.core.clock import Clock
from oncer.store.base import LedgerStore

logger = logging.getLogger("oncer")

Busy = Literal["action_busy", "shared_busy"]

_FIRST_BACKOFF_SECONDS = 0.05
_MAX_BACKOFF_SECONDS = 1.0


def new_owner() -> str:
    """A lease owner ID, unique per run so two coroutines never share a lease."""
    return f"{os.getpid()}:{secrets.token_hex(6)}"


@dataclass
class LeaseHold:
    """Leases held for one run, kept alive by a heartbeat until released."""

    store: LedgerStore
    clock: Clock
    action_id: str
    shared_keys: tuple[str, ...]
    owner: str
    ttl: float
    lost: bool = False
    _heartbeat: "asyncio.Task[None] | None" = field(default=None, repr=False)

    def start_heartbeat(self) -> None:
        """Renew the leases every ttl/3 until released or lost."""
        self._heartbeat = asyncio.create_task(self._renew_until_lost())

    async def release(self) -> None:
        """Stop the heartbeat and drop the leases. Never raises."""
        if self._heartbeat is not None:
            self._heartbeat.cancel()
            # wait() doesn't raise, so a cancellation of the caller isn't swallowed.
            await asyncio.wait([self._heartbeat])
        try:
            await self.store.release_leases(
                self.action_id, self.shared_keys, self.owner
            )
        except Exception as error:
            # The leases expire on their own; failing the caller would gain nothing.
            logger.warning(
                "oncer: releasing leases for %s failed (%s)",
                self.action_id,
                type(error).__name__,
            )

    async def _renew_until_lost(self) -> None:
        while True:
            # Real time, not self.clock: the heartbeat must keep pace with the
            # store's view of expiry, and a test's fake clock must not drive it.
            await asyncio.sleep(self.ttl / 3)
            try:
                renewed = await self.store.renew_leases(
                    self.action_id,
                    self.shared_keys,
                    self.owner,
                    self.clock.now(),
                    self.ttl,
                )
            except Exception as error:
                logger.warning(
                    "oncer: renewing the lease for %s failed (%s); retrying",
                    self.action_id,
                    type(error).__name__,
                )
                continue
            if not renewed:
                # The call keeps running (it can't be taken back); fencing will
                # reject this worker's status write when it finishes.
                self.lost = True
                logger.warning("oncer: lost the lease for %s", self.action_id)
                return


async def acquire(
    store: LedgerStore,
    clock: Clock,
    action_id: str,
    shared_keys: tuple[str, ...],
    *,
    ttl: float,
    wait: float,
) -> LeaseHold | Busy:
    """Take the leases and start the heartbeat, or say who is busy.

    A busy action lease returns at once (another worker owns this action). A busy
    shared lease is retried with backoff for up to `wait` seconds.
    """
    owner = new_owner()
    started = clock.now()
    backoff = _FIRST_BACKOFF_SECONDS
    while True:
        outcome = await store.acquire_leases(
            action_id, shared_keys, owner, clock.now(), ttl
        )
        if outcome == "acquired":
            hold = LeaseHold(store, clock, action_id, shared_keys, owner, ttl)
            hold.start_heartbeat()
            return hold
        remaining = wait - (clock.now() - started).total_seconds()
        if outcome == "action_busy" or remaining <= 0:
            return outcome
        await clock.sleep(min(backoff, remaining))
        backoff = min(backoff * 2, _MAX_BACKOFF_SECONDS)
