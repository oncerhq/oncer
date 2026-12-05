"""Turn run outcomes into metrics, and metrics into tables and JSON."""

import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

from apps.bench.plan import Scenario
from apps.bench.runners import NAIVE_ATTEMPTS, Runner, RunOutcome
from oncer.core.spec import ActionSpec

ONCER_ATTEMPTS = 1 + ActionSpec.auto_retry_after_not_found

RUNNER_LABELS: dict[Runner, str] = {"naive": "Naive retry", "oncer": "Oncer"}
COLUMNS = (
    "Scenario",
    "Runner",
    "Faults",
    "Effects",
    "Duplicates",
    "Lost",
    "Wrong reports",
    "Resolved by probe",
    "Left UNKNOWN",
)
DEFINITIONS = (
    ("Faults", "faults injected (or crashes, in the crash row)"),
    ("Effects", "records created in the CRM; the ideal is one per run"),
    ("Duplicates", "records beyond the first, over all runs"),
    ("Lost", "runs that ended with no record, whatever the agent was told"),
    (
        "Wrong reports",
        'runs reported as success with no record, or as failed with one; "unknown" '
        "is never counted as wrong",
    ),
    ("Resolved by probe", "runs that went UNKNOWN and were settled automatically"),
    ("Left UNKNOWN", "runs Oncer could not settle: they are waiting for a human"),
)
_NOT_APPLICABLE = "—"


@dataclass(frozen=True)
class Metrics:
    """One row of the table."""

    runs: int
    faults: int
    effects: int
    duplicates: int
    lost: int
    wrong_reports: int
    resolved_by_probe: int | None
    left_unknown: int | None
    told_in_progress: int | None
    unplanned_timeouts: int = 0
    """Timeouts of calls with no timing fault injected; must be 0 to publish."""


@dataclass(frozen=True)
class Row:
    """A scenario run with one runner: its metrics and every run behind them."""

    scenario: Scenario
    runner: Runner
    metrics: Metrics
    outcomes: Sequence[RunOutcome]


def is_wrong_report(outcome: RunOutcome) -> bool:
    """Told success but nothing exists, or told failed but it happened."""
    if outcome.reported == "success":
        return outcome.records == 0
    if outcome.reported == "failed":
        return outcome.records > 0
    return False


def summarize(runner: Runner, outcomes: Sequence[RunOutcome]) -> Metrics:
    """The metrics for one row."""
    oncer = runner == "oncer"
    settled = ("COMMITTED", "FAILED")
    return Metrics(
        runs=len(outcomes),
        faults=sum(len(outcome.faults) for outcome in outcomes),
        effects=sum(outcome.records for outcome in outcomes),
        duplicates=sum(max(outcome.records - 1, 0) for outcome in outcomes),
        lost=sum(outcome.records == 0 for outcome in outcomes),
        wrong_reports=sum(is_wrong_report(outcome) for outcome in outcomes),
        resolved_by_probe=(
            sum(o.probed and o.ledger_status in settled for o in outcomes)
            if oncer
            else None
        ),
        left_unknown=(
            sum(o.ledger_status not in settled for o in outcomes) if oncer else None
        ),
        told_in_progress=(
            sum(outcome.told_in_progress for outcome in outcomes) if oncer else None
        ),
        unplanned_timeouts=sum(outcome.unplanned_timeouts for outcome in outcomes),
    )


def warnings(rows: Sequence[Row]) -> list[str]:
    """What makes these numbers unfit to publish: faults nobody chose to inject."""
    affected = [row for row in rows if row.metrics.unplanned_timeouts]
    if not affected:
        return []
    where = "; ".join(
        f"{row.scenario.label} ({row.runner}): "
        f"{_plural(row.metrics.unplanned_timeouts, 'timeout')}"
        for row in affected
    )
    return [
        "WARNING: calls timed out that had no timing fault injected, so these"
        f" rows include faults nobody chose: {where}. The machine was"
        " probably too busy; don't publish these numbers, run again."
    ]


def _cells(row: Row) -> list[str]:
    metrics = row.metrics

    def show(value: int | None) -> str:
        return _NOT_APPLICABLE if value is None else str(value)

    return [
        row.scenario.label,
        RUNNER_LABELS[row.runner],
        show(metrics.faults),
        show(metrics.effects),
        show(metrics.duplicates),
        show(metrics.lost),
        show(metrics.wrong_reports),
        show(metrics.resolved_by_probe),
        show(metrics.left_unknown),
    ]


def notes(rows: Sequence[Row]) -> list[str]:
    """Things a reader needs that the columns don't show. Always the same for the
    same seed: timing-dependent counts stay in results.json."""
    found = []
    for row in rows:
        if row.runner != "oncer":
            continue
        label = row.scenario.label
        lost = [outcome for outcome in row.outcomes if outcome.records == 0]
        if lost:
            failed = sum(outcome.reported == "failed" for outcome in lost)
            unknown = sum(outcome.reported == "unknown" for outcome in lost)
            found.append(
                f"{label}: Oncer reported its {_plural(len(lost), 'lost run')} "
                "to the agent "
                f"({failed} FAILED after the probe found nothing, {unknown} UNKNOWN). "
                f"By default Oncer makes up to {ONCER_ATTEMPTS} attempts, retrying "
                "only after its probe confirms nothing was saved; the naive loop "
                f"makes up to {NAIVE_ATTEMPTS}."
            )
        if row.metrics.told_in_progress:
            created = (
                "none created a record"
                if row.metrics.duplicates == 0
                else "some still created records"
            )
            found.append(
                f"{label}: the Oncer agents that lost the race were told "
                '"in progress" (UNKNOWN), or COMMITTED if the winner had already '
                f"finished; {created}."
            )
    return found


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def summary(rows: Sequence[Row], runs: int, fault_rate: float) -> str:
    """One line of totals, computed from the rows; the misconfiguration pair is left
    out."""
    kept = [row for row in rows if row.scenario.headline]
    scenarios = len({row.scenario.name for row in kept})

    def total(runner: Runner, metric: str) -> int:
        return sum(
            getattr(row.metrics, metric) or 0 for row in kept if row.runner == runner
        )

    excluded = len(kept) < len(rows)
    scope = f"{_plural(scenarios, 'scenario')} × {_plural(runs, 'run')}"
    scope += f" ({fault_rate:.0%} of calls faulted"
    scope += ", excluding the misconfiguration check)" if excluded else ")"
    return (
        f"Across {scope}: naive retries created "
        f"{_plural(total('naive', 'duplicates'), 'duplicate')}, "
        f"{_plural(total('naive', 'lost'), 'lost action')} and "
        f"{_plural(total('naive', 'wrong_reports'), 'wrong report')}; Oncer created "
        f"{_plural(total('oncer', 'duplicates'), 'duplicate')}, "
        f"{_plural(total('oncer', 'lost'), 'lost action')} and "
        f"{_plural(total('oncer', 'wrong_reports'), 'wrong report')}, and flagged "
        f"{_plural(total('oncer', 'left_unknown'), 'outcome')} for a human."
    )


MISCONFIGURATION_HEADING = "What happens if Oncer is misconfigured"
MISCONFIGURATION_TEXT = (
    "The same system twice: a lost response after the save, and new records that"
    " show up in search only after a delay. A probe can't see a record before the"
    " system shows it, so set `visibility_delay` to at least the system's delay, or"
    " run shadow mode first to check whether your wait is long enough."
)


def compact_table(rows: Sequence[Row]) -> str:
    """The README table: the headline scenarios, naive and Oncer side by side."""
    return _side_by_side([row for row in rows if row.scenario.headline], "Scenario")


def misconfiguration_table(rows: Sequence[Row]) -> str:
    """The same system with Oncer's wait set right, then too short."""
    pair = [row for row in rows if not row.scenario.headline]
    return _side_by_side(pair, "Setup") if pair else ""


def _side_by_side(rows: Sequence[Row], first_column: str) -> str:
    lines = [
        f"| {first_column} | Naive: duplicates / lost "
        "| Oncer: duplicates / lost / flagged for a human |",
        "|:---|---:|---:|",
    ]
    by_runner = {(row.scenario.name, row.runner): row.metrics for row in rows}
    labels = {row.scenario.name: row.scenario.label for row in rows}
    for name, label in labels.items():
        naive, oncer = by_runner.get((name, "naive")), by_runner.get((name, "oncer"))
        naive_cell = f"{naive.duplicates} / {naive.lost}" if naive else _NOT_APPLICABLE
        oncer_cell = (
            f"{oncer.duplicates} / {oncer.lost} / {oncer.left_unknown}"
            if oncer
            else _NOT_APPLICABLE
        )
        lines.append(f"| {label} | {naive_cell} | {oncer_cell} |")
    return "\n".join(lines) + "\n"


def terminal_table(rows: Sequence[Row], heading: str) -> str:
    """An aligned plain-text table, numbers right-aligned."""
    table = [list(COLUMNS), *(_cells(row) for row in rows)]
    widths = [max(len(line[i]) for line in table) for i in range(len(COLUMNS))]

    def line(cells: list[str]) -> str:
        padded = [
            cell.ljust(width) if i < 2 else cell.rjust(width)
            for i, (cell, width) in enumerate(zip(cells, widths, strict=True))
        ]
        return "  ".join(padded).rstrip()

    rule = "  ".join("-" * width for width in widths)
    body = [line(table[0]), rule]
    for previous, cells in zip([None, *table[1:]], table[1:], strict=False):
        if previous is not None and previous[0] != cells[0]:
            body.append("")
        body.append(line(cells))
    extra = [f"Note: {note}" for note in notes(rows)]
    alarms = warnings(rows)
    top = [heading, "", *alarms, *([""] if alarms else [])]
    return "\n".join([*top, *body, "", *extra, *_definition_lines()]).rstrip()


def _definition_lines() -> list[str]:
    return [f"{name}: {meaning}." for name, meaning in DEFINITIONS]


def full_table(rows: Sequence[Row]) -> str:
    """Every column, then the notes and the column definitions."""
    lines = ["| " + " | ".join(COLUMNS) + " |"]
    lines.append("|" + "|".join([":---", ":---"] + ["---:"] * (len(COLUMNS) - 2)) + "|")
    for row in rows:
        lines.append("| " + " | ".join(_cells(row)) + " |")
    lines.append("")
    lines.extend(f"- {note}" for note in notes(rows))
    lines.extend(f"- **{name}**: {meaning}." for name, meaning in DEFINITIONS)
    return "\n".join(lines) + "\n"


def results_markdown(
    rows: Sequence[Row], heading: str, command: str, summary_line: str
) -> str:
    """results.md: the summary, the compact README table, then the full table."""
    return "\n".join(
        [
            f"# {heading}",
            "",
            f"`{command}`",
            "",
            summary_line,
            "",
            *(f"**{alarm}**\n" for alarm in warnings(rows)),
            "## Summary table (for the README)",
            "",
            compact_table(rows),
            *_misconfiguration_section(rows),
            "## Full table (for docs/benchmark.md)",
            "",
            full_table(rows),
        ]
    )


def _misconfiguration_section(rows: Sequence[Row]) -> list[str]:
    table = misconfiguration_table(rows)
    if not table:
        return []
    return [f"## {MISCONFIGURATION_HEADING}", "", MISCONFIGURATION_TEXT, "", table]


# Any: JSON values are heterogeneous by nature; this dict is only ever serialised.
def results_json(
    rows: Sequence[Row], settings: dict[str, Any], environment: dict[str, Any]
) -> str:
    """Settings, environment, metrics, and every run behind them."""
    document = {
        "settings": settings,
        "environment": environment,
        "warnings": warnings(rows),
        "rows": [
            {
                "scenario": row.scenario.name,
                "label": row.scenario.label,
                "runner": row.runner,
                "metrics": asdict(row.metrics),
                "runs": [asdict(outcome) for outcome in row.outcomes],
            }
            for row in rows
        ],
    }
    return json.dumps(document, indent=2) + "\n"
