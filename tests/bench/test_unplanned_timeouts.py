"""A slow machine must not add faults the benchmark didn't choose to inject."""

import itertools
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import pytest
from bench_support import TIME_SCALE

from apps.bench.drivers import ApiDriver
from apps.bench.harness import BenchSettings, run_bench
from apps.bench.report import results_json, results_markdown, terminal_table, warnings
from apps.demo_crm.client import NewOpportunity

pytestmark = pytest.mark.slow

UNIT = 0.3  # the response timeout the bench tests use


def settings(out: Path) -> BenchSettings:
    return BenchSettings(
        runs=1,
        seed=1,
        fault_rate=0.0,  # nothing injected
        browser=False,
        concurrency=1,
        scenarios=("repeat_call",),
        out=out,
        response_timeout=UNIT,
        time_scale=TIME_SCALE,
    )


def slow_first_response(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """The CRM answers the first create late, as on a busy CI machine.

    `seconds` is at the published scale; it's scaled like the bench's own timings.
    """
    original = ApiDriver.create
    calls = itertools.count(1)

    async def create(
        self: ApiDriver, opportunity: NewOpportunity, faults: Mapping[str, str]
    ) -> str:
        if next(calls) == 1:
            faults = {**faults, "slow_save": str(seconds * TIME_SCALE)}
        return await original(self, opportunity, faults)

    monkeypatch.setattr(ApiDriver, "create", create)


async def test_a_slow_answer_without_a_timing_fault_adds_no_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow_first_response(monkeypatch, UNIT * 1.3)  # just past the old timeout
    [naive, checked, _] = await run_bench(settings(tmp_path))
    [outcome] = naive.outcomes
    assert outcome.records == 2  # the call and the agent's repeat, nothing more
    assert naive.metrics.duplicates == 1
    # Check then retry checks before the repeat, so it doesn't repeat the save.
    assert checked.outcomes[0].records == 1


async def test_an_unplanned_timeout_is_reported_not_just_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patient = replace(settings(tmp_path), patient_timeout=0.5)
    slow_first_response(monkeypatch, 0.8)  # past even the patient timeout
    rows = await run_bench(patient)
    naive = rows[0]
    assert naive.outcomes[0].unplanned_timeouts == 1
    assert naive.metrics.unplanned_timeouts == 1
    assert naive.outcomes[0].faults == []  # nothing was injected

    [alarm] = warnings(rows)
    assert alarm.startswith("WARNING: calls timed out that had no timing fault")
    assert "Agent repeats the call after success (naive): 1 timeout" in alarm
    assert "don't publish these numbers" in alarm
    assert alarm in terminal_table(rows, "heading")
    assert f"**{alarm}**" in results_markdown(rows, "heading", "cmd", "summary")
    assert alarm in results_json(rows, {}, {})


async def test_timeouts_in_timing_scenarios_are_the_planned_ones(
    tmp_path: Path,
) -> None:
    planned = replace(settings(tmp_path), scenarios=("drop_response",), fault_rate=1.0)
    rows = await run_bench(planned)
    assert all(row.metrics.faults for row in rows)
    assert [row.metrics.unplanned_timeouts for row in rows] == [0, 0, 0]
    assert warnings(rows) == []


async def test_an_unfaulted_call_in_a_timing_scenario_waits_patiently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The CI flake: in a timing scenario, a call with no fault injected answered
    # just past the short timeout, so counts changed between identical runs.
    original = ApiDriver.create
    seen: set[str] = set()

    async def slow_first_call_of_each_run(
        self: ApiDriver, opportunity: NewOpportunity, faults: Mapping[str, str]
    ) -> str:
        if opportunity.email not in seen and not faults:
            seen.add(opportunity.email)
            faults = {"slow_save": str(UNIT * 1.3 * TIME_SCALE)}
        return await original(self, opportunity, faults)

    monkeypatch.setattr(ApiDriver, "create", slow_first_call_of_each_run)
    rows = await run_bench(replace(settings(tmp_path), scenarios=("drop_response",)))
    naive, checked, guarded = rows
    assert [row.metrics.faults for row in rows] == [0, 0, 0]
    assert [row.metrics.unplanned_timeouts for row in rows] == [0, 0, 0]
    assert naive.outcomes[0].records == 1  # no timeout, so no retry
    assert checked.outcomes[0].records == 1
    assert guarded.metrics.resolved_by_probe == 0
