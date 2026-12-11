"""The benchmark end to end, against a real demo CRM (and Chromium, if installed)."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from pathlib import Path

import httpx
import pytest
from bench_support import TIME_SCALE
from demo_crm_support import skip_if_chromium_missing
from playwright.async_api import Error as PlaywrightError

from apps.bench import __main__ as cli
from apps.bench import crash_worker
from apps.bench.drivers import api_driver, count_records
from apps.bench.harness import BenchSettings, run_bench
from apps.bench.plan import SCENARIO_NAMES, FaultPlan
from apps.bench.report import Row, full_table
from apps.bench.runners import Bench, crash_once
from apps.demo_crm.client import NewOpportunity
from oncer.store import SqliteStore

# Each runs real scenarios against a real CRM: tens of seconds in all.
pytestmark = pytest.mark.slow

RUNS = 2


def settings(out: Path, **changes: object) -> BenchSettings:
    base = BenchSettings(
        runs=RUNS,
        seed=1,
        fault_rate=1.0,
        browser=False,
        concurrency=10,
        scenarios=SCENARIO_NAMES,
        out=out,
        response_timeout=0.3,
        time_scale=TIME_SCALE,
    )
    return BenchSettings(**{**asdict(base), **changes})


def by_key(rows: list[Row]) -> dict[tuple[str, str], Row]:
    return {(row.scenario.name, row.runner): row for row in rows}


async def test_with_every_call_faulted(tmp_path: Path) -> None:
    rows = by_key(await run_bench(settings(tmp_path)))

    # Naive: three attempts, each saved and each reported as an error.
    for fault in ("drop_response", "error_after_commit", "slow_save"):
        naive = rows[fault, "naive"].metrics
        assert (naive.effects, naive.wrong_reports) == (3 * RUNS, RUNS)
    assert rows["drop_before_save", "naive"].metrics.lost == RUNS
    assert rows["repeat_call", "naive"].metrics.duplicates == RUNS
    assert rows["race", "naive"].metrics.duplicates >= 4 * RUNS

    # Check then retry: with no search lag, the check after the first timeout finds
    # the record, so there is no retry and no duplicate.
    def checked(scenario: str) -> Row:
        return rows[scenario, "check_then_retry"]

    for fault in ("drop_response", "error_after_commit", "slow_save"):
        metrics = checked(fault).metrics
        assert (metrics.effects, metrics.duplicates, metrics.wrong_reports) == (
            RUNS,
            0,
            0,
        ), fault
    assert checked("drop_before_save").metrics.lost == RUNS
    assert checked("repeat_call").metrics.duplicates == 0  # checked before the repeat
    assert checked("crash").metrics.duplicates == 0  # checked after the restart
    assert checked("crash").metrics.faults == RUNS
    # Search lags: the check right after the first timeout misses the record.
    assert checked("visibility_delay").metrics.duplicates >= RUNS
    # Lagging far behind, every check misses: three records, reported as failed.
    misconfigured = checked("visibility_delay_short").metrics
    assert (misconfigured.effects, misconfigured.wrong_reports) == (3 * RUNS, RUNS)
    assert all(row.metrics.unplanned_timeouts == 0 for row in rows.values())

    for (scenario, runner), row in rows.items():
        if runner != "oncer":
            continue
        if scenario == "visibility_delay_short":
            # The guarantee depends on configuration: a short wait duplicates, and
            # can report FAILED for a write that happened (never the reverse).
            assert row.metrics.duplicates > 0
            assert all(
                outcome.reported != "success" or outcome.records
                for outcome in row.outcomes
            )
        else:
            assert row.metrics.wrong_reports == 0, scenario
            assert row.metrics.duplicates == 0, scenario
    # Never saved, and the retry is lost too: reported FAILED after the probe.
    lost = rows["drop_before_save", "oncer"]
    assert lost.metrics.lost == RUNS
    assert {o.reported for o in lost.outcomes} == {"failed"}
    assert rows["drop_response", "oncer"].metrics.resolved_by_probe == RUNS
    assert rows["crash", "oncer"].metrics.faults == RUNS

    ledgers = list((tmp_path / "ledgers").glob("*.db"))
    assert ledgers
    stored = b"".join(path.read_bytes() for path in ledgers)
    assert b"@bench.example" in stored  # business keys are stored...
    for row in rows.values():
        for outcome in row.outcomes:
            phone = f"+1 555 7{outcome.run:04d}".encode()
            assert phone not in stored  # ...declared sensitive fields never are


async def test_the_same_seed_gives_the_same_table(tmp_path: Path) -> None:
    chosen = settings(
        tmp_path,
        runs=4,
        fault_rate=0.5,
        response_timeout=None,
        scenarios=("drop_response", "visibility_delay_short", "crash"),
    )
    first, second = [await run_bench(chosen) for _ in range(2)]
    assert full_table(first) == full_table(second)
    assert [row.metrics for row in first] == [row.metrics for row in second]
    assert any(row.metrics.faults for row in first)


def test_cli_prints_and_writes_results(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    cli.main(["--runs", "1", "--scenario", "repeat_call", "--out", str(out)])
    printed = capsys.readouterr().out
    assert printed.startswith(
        "Naive retry vs check then retry vs Oncer: 1 runs per row"
    )
    assert "Agent repeats the call after success" in printed
    markdown = (out / "results.md").read_text()
    assert "`uv run python -m apps.bench --runs 1 --scenario repeat_call --out " in (
        markdown
    )
    assert "Across 1 scenario × 1 run (20% of calls faulted)" in markdown
    assert '"driver": "api"' in (out / "results.json").read_text()


async def test_a_crash_worker_that_dies_early_is_an_error(
    crm: str, tmp_path: Path
) -> None:
    async with httpx.AsyncClient(base_url=crm) as admin, api_driver(crm) as driver:
        bench = Bench(driver, admin, crm, FaultPlan(1, 1.0), 1, 1, tmp_path)
        opportunity = NewOpportunity(name="A", email="a@bench.example")
        # The worker can't open a ledger in a missing folder, so it exits.
        unusable = tmp_path / "missing" / "ledger.db"
        for point in ("before_request", "after_save"):
            with pytest.raises(RuntimeError, match="exited early"):
                await crash_once(bench, "oncer", opportunity, point, ledger=unusable)


async def eventually(check: Callable[[], Awaitable[bool]]) -> None:
    for _ in range(500):
        if await check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("never happened")


@pytest.mark.parametrize("runner", ["naive", "check_then_retry", "oncer"])
async def test_the_crash_worker_hangs_at_its_crash_point(
    crm: str,
    tmp_path: Path,
    runner: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ledger = str(tmp_path / "ledger.db")
    await (await SqliteStore.open(ledger)).close()
    opportunity = NewOpportunity(name="A", email="a@bench.example", phone="1")
    async with httpx.AsyncClient(base_url=crm) as admin:
        before = asyncio.create_task(
            crash_worker.work("api", crm, runner, "before_request", ledger, opportunity)
        )

        async def ready() -> bool:
            return crash_worker.READY in capsys.readouterr().out

        await eventually(ready)
        before.cancel()
        # Let it finish (and release its lease) before the next call on this action.
        await asyncio.gather(before, return_exceptions=True)
        assert await count_records(admin, opportunity.email) == 0

        after = asyncio.create_task(
            crash_worker.work("api", crm, runner, "after_save", ledger, opportunity)
        )

        async def saved() -> bool:
            return await count_records(admin, opportunity.email) == 1

        await eventually(saved)
        assert not after.done()  # still waiting for the dropped response
        after.cancel()
        await asyncio.gather(after, return_exceptions=True)


async def test_the_browser_driver_runs_the_same_scenarios(tmp_path: Path) -> None:
    chosen = settings(
        tmp_path,
        runs=1,
        browser=True,
        concurrency=2,
        response_timeout=None,
        scenarios=("drop_response", "crash"),
    )
    try:
        rows = by_key(await run_bench(chosen))
    except PlaywrightError as error:
        skip_if_chromium_missing(error)
        raise
    assert rows["drop_response", "naive"].metrics.duplicates == 2
    assert rows["drop_response", "check_then_retry"].metrics.duplicates == 0
    assert rows["drop_response", "oncer"].metrics.duplicates == 0
    assert rows["drop_response", "oncer"].metrics.resolved_by_probe == 1
    assert rows["crash", "oncer"].metrics.duplicates == 0
