"""A worker process the benchmark kills mid-call.

Usage: python -m apps.bench.crash_worker DRIVER BASE_URL RUNNER POINT LEDGER
OPPORTUNITY_JSON. At "before_request" it prints READY and hangs before calling the
CRM; at "after_save" it calls with the response dropped, and the benchmark kills it
once the record exists. Either way it never finishes on its own.
"""

import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from apps.bench.drivers import Driver, api_driver, browser_driver
from apps.bench.plan import InjectedFaults
from apps.bench.runners import CRASH_LEASE_TTL, oncer_action
from apps.demo_crm.client import NewOpportunity
from oncer.store import SqliteStore

# Long, so the benchmark's kill always comes before the worker gives up.
HANG_SECONDS = 600.0
READY = "about to call"


@asynccontextmanager
async def _driver(name: str, base_url: str) -> AsyncIterator[Driver]:
    if name == "browser":
        async with browser_driver(base_url, 1, HANG_SECONDS) as driver:
            yield driver
    else:
        async with api_driver(base_url, HANG_SECONDS) as driver:
            yield driver


async def work(
    driver_name: str,
    base_url: str,
    runner: str,
    point: str,
    ledger: str,
    opportunity: NewOpportunity,
    lease_ttl: float = CRASH_LEASE_TTL,
) -> None:
    """Make the call, and hang at `point` until killed."""
    async with _driver(driver_name, base_url) as driver:

        async def create(opportunity: NewOpportunity) -> str:
            if point == "before_request":
                print(READY, flush=True)
                await asyncio.sleep(HANG_SECONDS)
            # Hangs until the worker is killed; the short timeout never matters.
            hang = InjectedFaults({"drop_response": "true"}, planned_timeout=True)
            return await driver.create(opportunity, hang)

        if runner != "oncer":
            # Naive or check-then-retry: a fresh job's check finds nothing, so
            # both die in the same create call.
            await create(opportunity)
        else:
            store = await SqliteStore.open(ledger)
            try:
                action = oncer_action(
                    create, driver, store, visibility_delay=0, lease_ttl=lease_ttl
                )
                await action(opportunity)
            finally:
                await store.close()


def main(argv: list[str]) -> None:
    """Parse the arguments and run the worker."""
    driver_name, base_url, runner, point, ledger, opportunity, lease_ttl = argv
    asyncio.run(
        work(
            driver_name,
            base_url,
            runner,
            point,
            ledger,
            NewOpportunity.model_validate_json(opportunity),
            float(lease_ttl),
        )
    )


if __name__ == "__main__":  # pragma: no cover
    main(sys.argv[1:])
