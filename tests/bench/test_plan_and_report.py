"""The benchmark's fault plan, metrics and output formats, without a CRM."""

import json
from collections import Counter
from collections.abc import Mapping

import httpx
import pytest

from apps.bench import __main__ as cli
from apps.bench import crash_worker
from apps.bench.drivers import ApiDriver
from apps.bench.harness import environment
from apps.bench.plan import SCENARIO_NAMES, SCENARIOS, FaultPlan, Scenario, fault_params
from apps.bench.report import (
    Row,
    can_duplicate,
    compact_table,
    duplicate_rate,
    full_table,
    is_wrong_report,
    misconfiguration_table,
    notes,
    rates_table,
    results_json,
    results_markdown,
    summarize,
    summary,
    terminal_table,
)
from apps.bench.runners import (
    Reported,
    Runner,
    RunOutcome,
    _most_definite,
    _Unexpected,
    check_then_retry_call,
)
from apps.demo_crm.client import NewOpportunity
from oncer import ProbeResult

SCENARIO = {scenario.name: scenario for scenario in SCENARIOS}


def outcome(
    reported: Reported = "success",
    records: int = 1,
    *,
    faults: list[str] | None = None,
    probed: bool = False,
    ledger_status: str | None = None,
    told_in_progress: int = 0,
) -> RunOutcome:
    return RunOutcome(
        run=1,
        email="a@bench.example",
        reported=reported,
        faults=faults or [],
        records=records,
        probed=probed,
        ledger_status=ledger_status,
        told_in_progress=told_in_progress,
    )


def row(scenario: Scenario, runner: Runner, outcomes: list[RunOutcome]) -> Row:
    return Row(scenario, runner, summarize(runner, outcomes), outcomes)


def test_the_plan_depends_only_on_its_seed() -> None:
    plan = FaultPlan(seed=7, rate=0.5)
    calls = [(s, r, c) for s in ("a", "b") for r in range(1, 30) for c in (1, 2)]
    first = [plan.fires(*call) for call in calls]
    assert first == [FaultPlan(seed=7, rate=0.5).fires(*call) for call in calls]
    assert first != [FaultPlan(seed=8, rate=0.5).fires(*call) for call in calls]
    assert 0 < sum(first) < len(first)
    points = {plan.crash_point("crash", run) for run in range(1, 30)}
    assert points == {"before_request", "after_save"}


def test_rate_zero_and_one_are_never_and_always() -> None:
    assert not any(FaultPlan(1, 0.0).fires("s", run, 1) for run in range(50))
    assert all(FaultPlan(1, 1.0).fires("s", run, 1) for run in range(50))


def test_fault_params() -> None:
    assert fault_params("drop_response", 0.5) == {"drop_response": "true"}
    assert fault_params("slow_save", 0.5) == {"slow_save": "1.5"}


@pytest.mark.parametrize(
    ("reported", "records", "wrong"),
    [
        ("success", 1, False),
        ("success", 0, True),
        ("success", 3, False),
        ("failed", 0, False),
        ("failed", 1, True),
        ("unknown", 0, False),
        ("unknown", 2, False),
    ],
)
def test_wrong_reports(reported: Reported, records: int, wrong: bool) -> None:
    assert is_wrong_report(outcome(reported, records)) is wrong


def test_summarize_counts_what_really_happened() -> None:
    outcomes = [
        outcome(
            "success",
            1,
            faults=["drop_response on call 1"],
            probed=True,
            ledger_status="COMMITTED",
        ),
        outcome("failed", 0, faults=["x", "y"], probed=True, ledger_status="FAILED"),
        outcome("unknown", 2, ledger_status="UNKNOWN", told_in_progress=3),
        outcome("success", 3, ledger_status="COMMITTED"),
    ]
    metrics = summarize("oncer", outcomes)
    assert (metrics.runs, metrics.faults, metrics.effects) == (4, 3, 6)
    assert (metrics.duplicates, metrics.lost, metrics.wrong_reports) == (3, 1, 0)
    assert (metrics.resolved_by_probe, metrics.left_unknown) == (2, 1)
    assert metrics.told_in_progress == 3
    naive = summarize("naive", outcomes)
    assert (
        naive.resolved_by_probe is naive.left_unknown is naive.told_in_progress is None
    )


def test_notes_explain_lost_runs_and_races_honestly() -> None:
    lost = row(
        SCENARIO["drop_before_save"],
        "oncer",
        [
            outcome("failed", 0, ledger_status="FAILED"),
            outcome("unknown", 0, ledger_status="UNKNOWN"),
        ],
    )
    clean_race = row(
        SCENARIO["race"],
        "oncer",
        [outcome(told_in_progress=4, ledger_status="COMMITTED")],
    )
    leaky_race = row(
        SCENARIO["race"],
        "oncer",
        [outcome(records=2, told_in_progress=1, ledger_status="COMMITTED")],
    )
    naive_lost = row(SCENARIO["drop_before_save"], "naive", [outcome("failed", 0)])
    found = notes([lost, clean_race, leaky_race, naive_lost])
    assert len(found) == 3
    assert (
        "2 lost runs" in found[0] and "1 FAILED" in found[0] and "1 UNKNOWN" in found[0]
    )
    assert found[1].endswith("none created a record.")
    assert found[2].endswith("some still created records.")


def sample_rows() -> list[Row]:
    return [
        row(SCENARIO["drop_response"], "naive", [outcome(records=2, faults=["f"])]),
        row(SCENARIO["drop_response"], "check_then_retry", [outcome(faults=["f"])]),
        row(
            SCENARIO["drop_response"],
            "oncer",
            [outcome(probed=True, ledger_status="COMMITTED")],
        ),
        row(SCENARIO["repeat_call"], "naive", [outcome(records=2)]),
        row(SCENARIO["repeat_call"], "check_then_retry", [outcome()]),
        row(SCENARIO["repeat_call"], "oncer", [outcome(ledger_status="COMMITTED")]),
    ]


def test_terminal_table_is_aligned_and_grouped() -> None:
    text = terminal_table(sample_rows(), "Heading")
    lines = text.splitlines()
    assert lines[0] == "Heading"
    header, rule = lines[2], lines[3]
    assert header.startswith("Scenario") and set(rule) <= {"-", " "}
    table = lines[2:11]
    assert table[5] == ""  # a blank line between scenarios
    rows = [line for line in table[2:] if line]
    assert all(len(line) == len(rows[0]) for line in rows)
    assert "Naive retry" in rows[0] and rows[0].rstrip().endswith("—")
    assert "Check then retry" in rows[1] and rows[1].rstrip().endswith("—")
    assert "Left UNKNOWN:" in text


def test_full_table_has_every_row_and_definition() -> None:
    text = full_table(sample_rows())
    table = [line for line in text.splitlines() if line.startswith("|")]
    assert len(table) == 2 + 6
    assert table[1] == "|:---|:---|---:|---:|---:|---:|---:|---:|---:|"
    repeat = "| Agent repeats the call after success | Naive retry |"
    assert f"{repeat} 0 | 2 | 1 | 0 | 0 | — | — |" in table
    checked = "| Agent repeats the call after success | Check then retry |"
    assert f"{checked} 0 | 1 | 0 | 0 | 0 | — | — |" in table
    assert "- **Wrong reports**:" in text


def test_compact_table_puts_runners_side_by_side() -> None:
    lines = compact_table(sample_rows()).splitlines()
    assert lines[0] == (
        "| Scenario | Naive: duplicates / lost "
        "| Check then retry: duplicates / lost "
        "| Oncer: duplicates / lost / flagged for a human |"
    )
    assert lines[1] == "|:---|---:|---:|---:|"
    assert lines[2:] == [
        "| Response lost after save | 1 / 0 | 0 / 0 | 0 / 0 / 0 |",
        "| Agent repeats the call after success | 1 / 0 | 0 / 0 | 0 / 0 / 0 |",
    ]
    naive_only = compact_table(sample_rows()[:1]).splitlines()[2]
    assert naive_only == "| Response lost after save | 1 / 0 | — | — |"


def misconfiguration_rows() -> list[Row]:
    right, short = SCENARIO["visibility_delay_long"], SCENARIO["visibility_delay_short"]
    return [
        row(right, "naive", [outcome(records=5)]),
        row(right, "check_then_retry", [outcome(records=3)]),
        row(right, "oncer", [outcome(records=1, ledger_status="COMMITTED")]),
        row(short, "naive", [outcome(records=5)]),
        row(short, "check_then_retry", [outcome(records=3)]),
        row(short, "oncer", [outcome(records=9, ledger_status="COMMITTED")]),
    ]


def test_the_misconfiguration_pair_is_one_system_with_two_waits() -> None:
    right, short = SCENARIO["visibility_delay_long"], SCENARIO["visibility_delay_short"]
    assert right.crm_visibility == short.crm_visibility
    assert right.oncer_visibility > right.crm_visibility > short.oncer_visibility
    assert not right.headline and not short.headline
    assert right.fault_plan == short.fault_plan == "visibility_delay_short"
    assert [s.name for s in SCENARIOS if s.headline][-1] == "visibility_delay"


def test_the_misconfiguration_pair_has_its_own_table() -> None:
    rows = [*sample_rows(), *misconfiguration_rows()]
    main = compact_table(rows)
    assert "Search wait" not in main and "Misconfigured" not in main
    assert misconfiguration_table(rows).splitlines()[2:] == [
        "| Search wait longer than the system's delay | 4 / 0 | 2 / 0 | 0 / 0 / 0 |",
        "| Misconfigured: search wait shorter than the system's delay | 4 / 0"
        " | 2 / 0 | 8 / 0 / 0 |",
    ]
    assert misconfiguration_table(sample_rows()) == ""
    text = results_markdown(rows, "Heading", "uv run x", "Summary.")
    assert "## What happens if Oncer is misconfigured" in text
    assert "set `visibility_delay` to at least the system's delay" in text
    assert "## What happens" not in results_markdown(
        sample_rows(), "Heading", "uv run x", "Summary."
    )


def test_summary_is_computed_and_leaves_out_the_misconfiguration_pair() -> None:
    rows = [
        *sample_rows(),
        row(SCENARIO["drop_before_save"], "naive", [outcome("success", 0)]),
        row(SCENARIO["drop_before_save"], "check_then_retry", [outcome("failed", 1)]),
        row(
            SCENARIO["drop_before_save"],
            "oncer",
            [outcome("unknown", 0, ledger_status="UNKNOWN")],
        ),
        *misconfiguration_rows(),
    ]
    assert summary(rows, 100, 0.2) == (
        "Across 3 scenarios × 100 runs (20% of calls faulted, excluding the "
        "misconfiguration check): naive retries created 2 duplicates, 1 lost action "
        "and 1 wrong report; check-then-retry created 0 duplicates, 0 lost actions "
        "and 1 wrong report; Oncer created 0 duplicates, 1 lost action and 0 wrong "
        "reports, and flagged 1 outcome for a human."
    )
    assert summary(sample_rows(), 1, 1.0).startswith(
        "Across 2 scenarios × 1 run (100% of calls faulted): "
    )


def test_results_markdown_starts_with_the_summary() -> None:
    text = results_markdown(sample_rows(), "Heading", "uv run x", "Summary.")
    lines = text.splitlines()
    assert lines[:5] == ["# Heading", "", "`uv run x`", "", "Summary."]
    assert "## Summary table (for the README)" in lines
    assert "## Full table (for docs/benchmark.md)" in lines


def test_results_json_keeps_every_run() -> None:
    document = json.loads(results_json(sample_rows(), {"seed": 1}, {"python": "3"}))
    assert document["settings"] == {"seed": 1}
    first = document["rows"][0]
    assert (first["scenario"], first["runner"]) == ("drop_response", "naive")
    assert first["metrics"]["duplicates"] == 1
    assert first["runs"][0]["faults"] == ["f"]


def test_most_definite() -> None:
    assert _most_definite(["unknown", "failed", "success"]) == "success"
    assert _most_definite(["unknown", "failed"]) == "failed"
    assert _most_definite(["unknown"]) == "unknown"


async def test_api_driver_retries_what_the_usual_loop_retries() -> None:
    driver = ApiDriver("http://127.0.0.1:9")
    request = httpx.Request("POST", "http://127.0.0.1:9")

    def status(code: int) -> httpx.HTTPStatusError:
        return httpx.HTTPStatusError(
            "x", request=request, response=httpx.Response(code)
        )

    try:
        assert driver.worth_retrying(httpx.ReadTimeout("slow"))
        assert driver.worth_retrying(status(503))
        assert not driver.worth_retrying(status(422))
    finally:
        await driver.close()


async def test_undeclared_errors_are_bench_bugs_not_unknowns() -> None:
    unexpected = _Unexpected(ApiDriver("http://127.0.0.1:9"))

    async def broken(_: object) -> str:
        raise ValueError("bug")

    async def declared(_: object) -> str:
        raise httpx.ReadTimeout("slow")

    for create in (declared, broken):
        with pytest.raises((ValueError, httpx.ReadTimeout)):
            await unexpected.guard(create)(None)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="benchmark bug: unexpected ValueError"):
        unexpected.check()


def test_cli_arguments() -> None:
    browser = cli.parse_args(["--browser"])
    assert (browser.runs, browser.concurrency) == (20, 5)
    assert browser.driver_name == "browser"
    api = cli.parse_args([])
    assert (api.runs, api.concurrency, api.fault_rate) == (100, 25, 0.2)
    assert api.scenarios == SCENARIO_NAMES
    for bad in (["--fault-rate", "2"], ["--runs", "0"], ["--scenario", "nope"]):
        with pytest.raises(SystemExit):
            cli.parse_args(bad)


def test_environment_names_the_code() -> None:
    found = environment()
    assert found["oncer"] and found["python"]
    assert found["git_commit"] is None or len(found["git_commit"]) == 40


def test_crash_worker_main_parses_its_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[object] = []

    async def fake_work(*args: object) -> None:
        seen.extend(args)

    monkeypatch.setattr(crash_worker, "work", fake_work)
    opportunity = NewOpportunity(name="A", email="a@b.c")
    arguments = ["api", "http://x", "oncer", "after_save", "l.db"]
    crash_worker.main([*arguments, opportunity.model_dump_json(), "2.0"])
    assert seen == [*arguments, opportunity, 2.0]  # the lease TTL, scaled


def test_faults_that_save_first_can_cause_a_duplicate() -> None:
    for fault in ("drop_response", "error_after_commit", "slow_save"):
        assert can_duplicate(f"{fault} on call 2")
    assert not can_duplicate("drop_before_save on call 1")
    assert can_duplicate("crash after_save")
    assert not can_duplicate("crash before_request")


def test_duplicate_rate_counts_first_then_percentage() -> None:
    saved = ["drop_response on call 1", "drop_response on call 2"]
    metrics = summarize(
        "naive", [outcome(records=2, faults=saved), outcome(records=1, faults=saved)]
    )
    assert metrics.duplicable_faults == 4
    assert duplicate_rate(metrics) == "1 of 4 (25%)"
    never_saved = summarize(
        "naive", [outcome("failed", 0, faults=["drop_before_save on call 1"])]
    )
    assert duplicate_rate(never_saved) == "—"  # no fault could have duplicated


def test_rates_table_covers_fault_scenarios_only() -> None:
    crash, lost = SCENARIO["crash"], SCENARIO["drop_response"]
    fault = ["drop_response on call 1"]
    rows = [
        row(lost, "naive", [outcome(records=2, faults=fault)]),
        row(lost, "check_then_retry", [outcome(faults=fault)]),
        row(lost, "oncer", [outcome(ledger_status="COMMITTED")]),
        row(SCENARIO["repeat_call"], "naive", [outcome(records=2)]),
        row(crash, "naive", [outcome(records=2, faults=["crash after_save"])]),
        row(crash, "check_then_retry", [outcome(faults=["crash before_request"])]),
        row(crash, "oncer", [outcome(faults=["crash after_save"])]),
    ]
    lines = rates_table(rows).splitlines()
    assert lines[0] == "| Scenario | Naive retry | Check then retry | Oncer |"
    assert lines[2:] == [
        "| Response lost after save | 1 of 1 (100%) | 0 of 1 (0%) | — |",
        "| Crash mid-call, then restart | 1 of 1 (100%) | — | 0 of 1 (0%) |",
    ]
    assert rates_table(sample_rows()[3:]) == ""  # repeats inject no faults
    text = results_markdown(rows, "Heading", "uv run x", "Summary.")
    assert "## Duplicate rates" in text
    document = json.loads(results_json(rows, {}, {}))
    assert document["rows"][0]["duplicate_rate"] == "1 of 1 (100%)"
    assert document["rows"][0]["metrics"]["duplicable_faults"] == 1


class FakeCrm:
    """A driver whose saves can fail after (or before) saving, and whose search can
    lag: just enough CRM for the check-then-retry loop."""

    name = "fake"
    response_timeout = 0.01
    call_errors: tuple[type[BaseException], ...] = (httpx.HTTPError,)

    def __init__(
        self, *, failures: list[str], visible: bool = True, existing: int = 0
    ) -> None:
        self.failures = failures  # per create call: "", "after_save", "before_save"
        self.visible = visible
        self.records = existing
        self.creates = 0
        self.finds = 0
        self.timeouts: Counter[str] = Counter()

    def use_timeout(self, seconds: float) -> None:
        pass

    async def create(
        self, opportunity: NewOpportunity, faults: Mapping[str, str]
    ) -> str:
        failure = (
            self.failures[self.creates] if self.creates < len(self.failures) else ""
        )
        self.creates += 1
        if failure == "rejected":
            request = httpx.Request("POST", "http://crm")
            raise httpx.HTTPStatusError(
                "422", request=request, response=httpx.Response(422)
            )
        if failure != "before_save":
            self.records += 1
        if failure:
            raise httpx.ReadTimeout("no answer")
        return str(self.records)

    async def find(self, email: str) -> ProbeResult:
        self.finds += 1
        seen = self.records if self.visible else 0
        if seen == 0:
            return ProbeResult.not_found()
        if seen > 1:
            return ProbeResult.ambiguous()
        return ProbeResult.found("1")

    def classify(self, error: BaseException) -> None:
        return None

    def worth_retrying(self, error: BaseException) -> bool:
        return isinstance(error, httpx.TransportError)


OPPORTUNITY = NewOpportunity(name="A", email="a@bench.example")


async def check_then_retry(crm: FakeCrm, *, check_first: bool = False) -> Reported:
    return await check_then_retry_call(
        crm, OPPORTUNITY, dict, check_first=check_first, time_scale=0
    )


async def test_check_then_retry_stops_when_the_check_finds_the_record() -> None:
    crm = FakeCrm(failures=["after_save"])
    assert await check_then_retry(crm) == "success"
    assert (crm.creates, crm.finds, crm.records) == (1, 1, 1)


async def test_check_then_retry_retries_when_nothing_was_saved() -> None:
    crm = FakeCrm(failures=["before_save"])
    assert await check_then_retry(crm) == "success"
    assert (crm.creates, crm.finds, crm.records) == (2, 1, 1)
    gone = FakeCrm(failures=["before_save"] * 3)
    assert await check_then_retry(gone) == "failed"
    assert (gone.creates, gone.finds, gone.records) == (3, 3, 0)


async def test_check_then_retry_duplicates_when_search_lags() -> None:
    # It checks at once: a record saved but not yet searchable looks absent.
    crm = FakeCrm(failures=["after_save"] * 3, visible=False)
    assert await check_then_retry(crm) == "failed"
    assert (crm.creates, crm.records) == (3, 3)


async def test_check_then_retry_trusts_2xx_and_never_checks_after_a_4xx() -> None:
    ok = FakeCrm(failures=[])
    assert await check_then_retry(ok) == "success"
    assert (ok.creates, ok.finds) == (1, 0)
    rejected = FakeCrm(failures=["rejected"])
    assert await check_then_retry(rejected) == "failed"
    assert (rejected.creates, rejected.finds) == (1, 0)


async def test_check_then_retry_can_check_before_calling() -> None:
    done = FakeCrm(failures=[], existing=1)
    assert await check_then_retry(done, check_first=True) == "success"
    assert (done.creates, done.finds) == (0, 1)
    # Two matches is still "it's there", as `if results:` would read it.
    twice = FakeCrm(failures=[], existing=2)
    assert await check_then_retry(twice, check_first=True) == "success"
    assert twice.creates == 0
    fresh = FakeCrm(failures=[])
    assert await check_then_retry(fresh, check_first=True) == "success"
    assert (fresh.creates, fresh.finds) == (1, 1)
