"""The three runners, naive, check-then-retry and Oncer, and how each runs one
scenario."""

import asyncio
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import httpx

import oncer
from apps.bench.drivers import (
    PATIENT_TIMEOUT,
    Driver,
    count_records,
    set_visibility_delay,
)
from apps.bench.plan import RACING_AGENTS, FaultPlan, Scenario, fault_params
from apps.demo_crm.client import NewOpportunity
from oncer.core.models import EventType
from oncer.store import SqliteStore

Runner = Literal["naive", "check_then_retry", "oncer"]
RUNNERS: tuple[Runner, ...] = ("naive", "check_then_retry", "oncer")
Reported = Literal["success", "failed", "unknown"]
CreateFunction = Callable[[NewOpportunity], Awaitable[str]]

NAIVE_ATTEMPTS = 3
NAIVE_BACKOFF_SECONDS = 0.05
# Short, so a restarted run can take over the crashed run's lease quickly.
CRASH_LEASE_TTL = 0.5
CRASH_WAIT_SECONDS = 30.0
_REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass
class RunOutcome:
    """What one run did, what its caller was told, and what really happened."""

    run: int
    email: str
    reported: Reported
    faults: list[str] = field(default_factory=list)
    records: int = 0
    action_id: str | None = None
    ledger_status: str | None = None
    probed: bool = False
    """Oncer only: the action went UNKNOWN and a probe was run to settle it."""
    told_in_progress: int = 0
    """Oncer only: callers told "in progress" because another call held the action."""
    unplanned_timeouts: int = 0
    """Calls that timed out though no timing fault was injected into them: a fault
    nobody chose (a slow machine), so the run's numbers can't be trusted."""


@dataclass(frozen=True)
class Bench:
    """Everything a scenario run needs."""

    driver: Driver
    admin: httpx.AsyncClient
    """Plain HTTP to the CRM for the truth and settings, never faulted."""
    base_url: str
    plan: FaultPlan
    runs: int
    concurrency: int
    ledger_dir: Path
    patient_timeout: float = PATIENT_TIMEOUT
    """The client timeout for every call not meant to time out."""
    time_scale: float = 1.0
    """Multiplies the fixed waits below (the driver's timeouts are already scaled)."""

    @property
    def crash_lease_ttl(self) -> float:
        """How long a crashed worker's lease lasts."""
        return CRASH_LEASE_TTL * self.time_scale


class FaultSchedule:
    """Hands out the faults for one run's create calls, in call order."""

    def __init__(self, bench: Bench, scenario: Scenario, run: int) -> None:
        self._bench = bench
        self._scenario = scenario
        self._run = run
        self._calls = 0
        self.injected: list[str] = []

    def next(self) -> dict[str, str]:
        """The query parameters for the next create call: a fault, or nothing."""
        self._calls += 1
        fault = self._scenario.fault
        if fault is None or not self._bench.plan.fires(
            self._scenario.fault_plan, self._run, self._calls
        ):
            return {}
        self.injected.append(f"{fault} on call {self._calls}")
        return fault_params(fault, self._bench.driver.response_timeout)


def opportunity_for(scenario: Scenario, runner: Runner, run: int) -> NewOpportunity:
    """A distinct opportunity per scenario, runner and run."""
    return NewOpportunity(
        name=f"Bench run {run}",
        email=f"{scenario.name}.{runner}.{run}@bench.example",
        phone=f"+1 555 7{run:04d}",
    )


async def run_scenario(
    bench: Bench, scenario: Scenario, runner: Runner
) -> list[RunOutcome]:
    """Run every run of `scenario` with `runner`, then count what really exists."""
    driver = bench.driver
    timeout = driver.response_timeout
    # The short timeout is only for calls carrying an injected timing fault.
    driver.use_timeout(bench.patient_timeout)
    driver.timeouts.clear()
    await set_visibility_delay(bench.admin, scenario.crm_visibility * timeout)
    try:
        if runner == "naive":
            outcomes = await _each_run(bench, scenario, runner, _naive_run)
        elif runner == "check_then_retry":
            outcomes = await _each_run(bench, scenario, runner, _check_then_retry_run)
        else:
            outcomes = await _oncer_runs(bench, scenario)
    finally:
        await set_visibility_delay(bench.admin, 0)
    for outcome in outcomes:
        outcome.records = await count_records(bench.admin, outcome.email)
        outcome.unplanned_timeouts = driver.timeouts[outcome.email]
    return outcomes


RunFunction = Callable[[Bench, Scenario, int, NewOpportunity], Awaitable[RunOutcome]]


async def _each_run(
    bench: Bench, scenario: Scenario, runner: Runner, run_one: RunFunction
) -> list[RunOutcome]:
    limit = asyncio.Semaphore(bench.concurrency)

    async def limited(run: int) -> RunOutcome:
        async with limit:
            opportunity = opportunity_for(scenario, runner, run)
            return await run_one(bench, scenario, run, opportunity)

    return list(
        await asyncio.gather(*(limited(run) for run in range(1, bench.runs + 1)))
    )


# Naive: the usual loop. Retry timeouts, lost connections and 5xx; trust any 2xx.


async def naive_call(
    driver: Driver,
    opportunity: NewOpportunity,
    faults: Callable[[], Mapping[str, str]],
    *,
    time_scale: float = 1.0,
) -> Reported:
    """Create, retrying up to NAIVE_ATTEMPTS times; "success" on the first 2xx."""
    for attempt in range(1, NAIVE_ATTEMPTS + 1):
        try:
            await driver.create(opportunity, faults())
        except driver.call_errors as error:
            if attempt == NAIVE_ATTEMPTS or not driver.worth_retrying(error):
                return "failed"
            await asyncio.sleep(NAIVE_BACKOFF_SECONDS * time_scale * 2 ** (attempt - 1))
        else:
            return "success"
    raise AssertionError("unreachable: the last attempt always returns")


async def _naive_run(
    bench: Bench, scenario: Scenario, run: int, opportunity: NewOpportunity
) -> RunOutcome:
    driver = bench.driver
    outcome = RunOutcome(run=run, email=opportunity.email, reported="failed")
    if scenario.kind == "fault":
        schedule = FaultSchedule(bench, scenario, run)
        outcome.reported = await naive_call(
            driver, opportunity, schedule.next, time_scale=bench.time_scale
        )
        outcome.faults = schedule.injected
    elif scenario.kind == "repeat":
        outcome.reported = await naive_call(
            driver, opportunity, dict, time_scale=bench.time_scale
        )
        if outcome.reported == "success":
            outcome.reported = await naive_call(
                driver, opportunity, dict, time_scale=bench.time_scale
            )
    elif scenario.kind == "race":
        overlap = _race_overlap(driver)
        reports = await asyncio.gather(
            *(
                naive_call(
                    driver, opportunity, lambda: overlap, time_scale=bench.time_scale
                )
                for _ in range(RACING_AGENTS)
            )
        )
        outcome.reported = _most_definite(reports)
    else:
        crash = _crash_plan(bench, scenario, run)
        if crash is not None:
            await crash_once(bench, "naive", opportunity, crash, ledger=None)
            outcome.faults = [f"crash {crash}"]
        # The job runs (again, after a crash): the naive code just calls again.
        outcome.reported = await naive_call(
            driver, opportunity, dict, time_scale=bench.time_scale
        )
    return outcome


# Check then retry: the naive loop, plus a search by email after each ambiguous
# failure (and, where the job may already have run, before calling). No ledger, no
# lease, and no wait for search to catch up with saves.


async def _already_saved(driver: Driver, opportunity: NewOpportunity) -> bool:
    # Any match counts: hand-written code checks "if results:".
    return (await driver.find(opportunity.email)).kind != "not_found"


async def check_then_retry_call(
    driver: Driver,
    opportunity: NewOpportunity,
    faults: Callable[[], Mapping[str, str]],
    *,
    check_first: bool = False,
    time_scale: float = 1.0,
) -> Reported:
    """Like `naive_call`, but search by email after each failure worth retrying:
    "success" if the record is there, else retry. With `check_first`, search
    before the first call too."""
    if check_first and await _already_saved(driver, opportunity):
        return "success"
    for attempt in range(1, NAIVE_ATTEMPTS + 1):
        try:
            await driver.create(opportunity, faults())
        except driver.call_errors as error:
            if not driver.worth_retrying(error):
                return "failed"
            if await _already_saved(driver, opportunity):
                return "success"
            if attempt == NAIVE_ATTEMPTS:
                return "failed"
            await asyncio.sleep(NAIVE_BACKOFF_SECONDS * time_scale * 2 ** (attempt - 1))
        else:
            return "success"
    raise AssertionError("unreachable: the last attempt always returns")


async def _check_then_retry_run(
    bench: Bench, scenario: Scenario, run: int, opportunity: NewOpportunity
) -> RunOutcome:
    driver = bench.driver
    scale = bench.time_scale
    outcome = RunOutcome(run=run, email=opportunity.email, reported="failed")
    if scenario.kind == "fault":
        schedule = FaultSchedule(bench, scenario, run)
        outcome.reported = await check_then_retry_call(
            driver, opportunity, schedule.next, time_scale=scale
        )
        outcome.faults = schedule.injected
    elif scenario.kind == "repeat":
        outcome.reported = await check_then_retry_call(
            driver, opportunity, dict, check_first=True, time_scale=scale
        )
        if outcome.reported == "success":
            outcome.reported = await check_then_retry_call(
                driver, opportunity, dict, check_first=True, time_scale=scale
            )
    elif scenario.kind == "race":
        overlap = _race_overlap(driver)
        reports = await asyncio.gather(
            *(
                check_then_retry_call(
                    driver,
                    opportunity,
                    lambda: overlap,
                    check_first=True,
                    time_scale=scale,
                )
                for _ in range(RACING_AGENTS)
            )
        )
        outcome.reported = _most_definite(reports)
    else:
        crash = _crash_plan(bench, scenario, run)
        if crash is not None:
            await crash_once(bench, "check_then_retry", opportunity, crash, ledger=None)
            outcome.faults = [f"crash {crash}"]
        # The job runs (again, after a crash): check first, then call.
        outcome.reported = await check_then_retry_call(
            driver, opportunity, dict, check_first=True, time_scale=scale
        )
    return outcome


# Oncer: the same create call, wrapped, with the API or UI probe.


def oncer_action(
    create: CreateFunction,
    driver: Driver,
    store: SqliteStore,
    *,
    visibility_delay: float,
    lease_ttl: float = 30.0,
) -> oncer.Action[str]:
    """`create` guarded by Oncer, keyed by email, probed by searching for the email."""

    async def probe(
        opportunity: NewOpportunity, ctx: oncer.Context
    ) -> oncer.ProbeResult:
        return await driver.find(opportunity.email)

    return oncer.wrap(
        create,
        type="crm.create_opportunity",
        keys=lambda opportunity: {"email": opportunity.email},
        probe=probe,
        classify_error=driver.classify,
        external_ref=str,
        visibility_delay=visibility_delay,
        sensitive_fields=["phone"],
        # Stored (redacted), so the redaction test has something to check.
        store_payload=True,
        lease_ttl=lease_ttl,
        store=store,
    )


class _Unexpected:
    """Collects errors the driver doesn't declare, so benchmark bugs aren't hidden
    as UNKNOWN outcomes (Oncer treats an unclassified error as ambiguous)."""

    def __init__(self, driver: Driver) -> None:
        self._driver = driver
        self.errors: list[BaseException] = []

    def guard(self, create: CreateFunction) -> CreateFunction:
        async def guarded(opportunity: NewOpportunity) -> str:
            try:
                return await create(opportunity)
            except Exception as error:
                if not isinstance(error, self._driver.call_errors):
                    self.errors.append(error)
                raise

        return guarded

    def check(self) -> None:
        if self.errors:
            raise RuntimeError(
                f"benchmark bug: unexpected {type(self.errors[0]).__name__}"
            ) from self.errors[0]


async def _oncer_runs(bench: Bench, scenario: Scenario) -> list[RunOutcome]:
    driver = bench.driver
    visibility = scenario.oncer_visibility * driver.response_timeout
    ledger = bench.ledger_dir / f"{scenario.name}.db"
    unexpected = _Unexpected(driver)
    schedules: dict[str, FaultSchedule] = {}

    async def create_with_faults(opportunity: NewOpportunity) -> str:
        schedule = schedules.get(opportunity.email)
        faults = schedule.next() if schedule is not None else {}
        return await driver.create(opportunity, faults)

    async def create_overlapping(opportunity: NewOpportunity) -> str:
        return await driver.create(opportunity, _race_overlap(driver))

    async with _stores(ledger, RACING_AGENTS) as stores:
        # One action (and ledger connection) per racing agent; others use the first.
        racers = [
            oncer_action(
                unexpected.guard(create_overlapping),
                driver,
                store,
                visibility_delay=visibility,
            )
            for store in stores
        ]
        action = oncer_action(
            unexpected.guard(create_with_faults),
            driver,
            stores[0],
            visibility_delay=visibility,
        )

        async def run_one(
            bench: Bench, scenario: Scenario, run: int, opportunity: NewOpportunity
        ) -> RunOutcome:
            outcome = RunOutcome(run=run, email=opportunity.email, reported="failed")
            if scenario.kind == "fault":
                schedules[opportunity.email] = FaultSchedule(bench, scenario, run)
                results = [await _enforced(action, opportunity)]
                outcome.faults = schedules[opportunity.email].injected
            elif scenario.kind == "repeat":
                results = [await _enforced(action, opportunity)]
                if results[0].status is oncer.Status.COMMITTED:
                    results = [await _enforced(action, opportunity)]
            elif scenario.kind == "race":
                results = list(
                    await asyncio.gather(
                        *(_enforced(racer, opportunity) for racer in racers)
                    )
                )
                outcome.told_in_progress = sum(
                    result.status is oncer.Status.UNKNOWN for result in results
                )
            else:
                crash = _crash_plan(bench, scenario, run)
                if crash is not None:
                    await crash_once(bench, "oncer", opportunity, crash, ledger=ledger)
                    outcome.faults = [f"crash {crash}"]
                    # Let the crashed worker's lease expire, as after a real restart.
                    await asyncio.sleep(bench.crash_lease_ttl * 1.5)
                results = [await _enforced(action, opportunity)]
            outcome.reported = _most_definite([_reported(r) for r in results])
            outcome.action_id = results[0].action_id
            return outcome

        outcomes = await _each_run(bench, scenario, "oncer", run_one)
        unexpected.check()
        for outcome in outcomes:
            await _read_ledger(stores[0], outcome)
    return outcomes


@asynccontextmanager
async def _stores(path: Path, count: int) -> AsyncIterator[list[SqliteStore]]:
    async with AsyncExitStack() as stack:
        stores = []
        for _ in range(count):
            store = await SqliteStore.open(path)
            stack.push_async_callback(store.close)
            stores.append(store)
        yield stores


async def _read_ledger(store: SqliteStore, outcome: RunOutcome) -> None:
    assert outcome.action_id is not None
    row = await store.get(outcome.action_id)
    events = await store.events(outcome.action_id)
    outcome.ledger_status = row.status.value
    outcome.probed = any(event.type is EventType.PROBE_RUN for event in events)


async def _enforced(
    action: oncer.Action[str], opportunity: NewOpportunity
) -> oncer.OncerResult[str]:
    result = await action(opportunity)
    # Enforce mode (the default) always returns an OncerResult.
    assert isinstance(result, oncer.OncerResult)
    return result


def _reported(result: oncer.OncerResult[str]) -> Reported:
    if result.status is oncer.Status.COMMITTED:
        return "success"
    if result.status is oncer.Status.FAILED:
        return "failed"
    return "unknown"


def _most_definite(reports: list[Reported]) -> Reported:
    """A run's outcome from several agents: success, else failed, else unknown."""
    for wanted in ("success", "failed"):
        if wanted in reports:
            return wanted
    return "unknown"


def _race_overlap(driver: Driver) -> dict[str, str]:
    # Not a fault: a save that takes a little while, so the racing calls overlap.
    return {"slow_save": str(driver.response_timeout * 0.4)}


# Crashes: a worker process is killed mid-call.


def _crash_plan(bench: Bench, scenario: Scenario, run: int) -> str | None:
    if not bench.plan.fires(scenario.fault_plan, run, 1):
        return None
    return bench.plan.crash_point(scenario.fault_plan, run)


async def crash_once(
    bench: Bench,
    runner: Runner,
    opportunity: NewOpportunity,
    point: str,
    *,
    ledger: Path | None,
) -> None:
    """Start a worker that makes the call, and kill it at `point`."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "apps.bench.crash_worker",
        bench.driver.name,
        bench.base_url,
        runner,
        point,
        str(ledger or ""),
        opportunity.model_dump_json(),
        str(bench.crash_lease_ttl),
        cwd=_REPO_ROOT,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        await asyncio.wait_for(
            _until_crash_point(bench, process, opportunity, point),
            CRASH_WAIT_SECONDS,
        )
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


async def _until_crash_point(
    bench: Bench,
    process: asyncio.subprocess.Process,
    opportunity: NewOpportunity,
    point: str,
) -> None:
    assert process.stdout is not None
    if point == "before_request":
        if await process.stdout.readline():
            return
        raise RuntimeError(await _worker_error(process))
    while True:
        if process.returncode is not None:
            raise RuntimeError(await _worker_error(process))
        if await count_records(bench.admin, opportunity.email):
            return
        await asyncio.sleep(0.02)


async def _worker_error(process: asyncio.subprocess.Process) -> str:
    assert process.stderr is not None
    error = (await process.stderr.read()).decode(errors="replace")
    return f"the crash worker exited early:\n{error}"
