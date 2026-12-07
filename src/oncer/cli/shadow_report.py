"""`oncer shadow-report`: what Oncer would have caught, in plain words.

Every number comes from events, never from current statuses, so running the
report again (with or without `--apply`) gives the same numbers.
"""

from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from oncer.cli.durations import Since, format_time
from oncer.cli.probing import (
    ApplyOutcome,
    ProbeCheck,
    SkipReason,
    apply_check,
    check_action,
)
from oncer.cli.text import table, wrap
from oncer.core.models import (
    ActionEvent,
    EventFilter,
    EventType,
    Mode,
    ShadowIssueFilter,
)
from oncer.store.base import LedgerStore

Category = Literal["repeat_calls", "races", "uncertain_writes"]
CATEGORIES: tuple[Category, ...] = ("repeat_calls", "races", "uncertain_writes")
_CATEGORY_OF: dict[str, Category] = {
    "would_block_duplicate": "repeat_calls",
    "would_report_in_progress": "races",
    "would_mark_unknown": "uncertain_writes",
}
EVENT_LIMIT = 1_000_000
EXAMPLES_PER_CATEGORY = 3

_SKIP_REASONS: dict[SkipReason, str] = {
    "payload_not_stored": "the payload wasn't stored. Fix: set store_payload=True on"
    " the action, or store_payload = true in the proxy's [[write]] table (shadow"
    " mode only needs it while you evaluate)",
    "no_probe": "the action has no probe. Fix: add probe= to the action, or a"
    " [write.probe] table to the proxy config, or check these by hand",
    "not_imported": "nothing declares the action. Fix: pass the module that"
    " declares it with --import, or the proxy config with --mcp-config",
    "declared_twice": "two actions declare the same type. Fix: give each action its"
    " own type",
    "payload_redacted": "the probe found nothing, but the stored payload has"
    " redacted (sensitive) fields, so it may have searched with the wrong values."
    " Check these by hand",
    "payload_mismatch": "the stored payload no longer fits the function's"
    " arguments (did the signature change?)",
    "probe_error": "the probe raised an error or timed out (details in each"
    " action's timeline)",
}


class CategoryCheck(BaseModel):
    """How the actions in one category looked when probed."""

    actions: int = 0
    duplicated: int = 0
    """The probe found more than one matching record ("ambiguous")."""
    one_record: int = 0
    no_record: int = 0
    not_checked: int = 0


class Applied(BaseModel):
    """What `--apply` changed."""

    committed: int = 0
    failed: int = 0
    needs_human: int = 0
    busy: int = 0


class ShadowReport(BaseModel):
    """Every number the report prints, also the `--json` output."""

    ledger: str
    period: str
    since: datetime
    until: datetime
    actions_recorded: int
    calls: dict[Category, int]
    actions: dict[Category, int]
    repeated_after_uncertain: int
    busy_waits: int
    payload_conflicts: int
    guard_probe_errors: int
    invalid_keys: dict[str, int]
    examples: dict[Category, list[str]]
    example_refs: dict[str, str] = {}
    """The record each example action produced, where its result named one."""
    probed: bool = False
    checks: dict[Category, CategoryCheck] | None = None
    repeat_calls_now_duplicated: int | None = None
    not_checked: dict[SkipReason, int] | None = None
    applied: Applied | None = None
    truncated: bool = False


async def build_report(
    store: LedgerStore,
    *,
    ledger: str,
    since: Since,
    now: datetime,
    probe: bool,
    apply: bool,
) -> ShadowReport:
    """Count findings since `since`; with `probe`, check each flagged action."""
    events = await store.find_events(
        EventFilter(
            since=since.at,
            types=(EventType.SHADOW_FINDING, EventType.INTENT_RECORDED),
            limit=EVENT_LIMIT,
        )
    )
    findings = _findings_by_action(events)
    flagged = {
        category: [a for a, found in findings.items() if found[_finding(category)]]
        for category in CATEGORIES
    }
    issues = await store.shadow_issues(ShadowIssueFilter(since=since.at, limit=10_000))
    report = ShadowReport(
        ledger=ledger,
        period=since.label,
        since=since.at,
        until=now,
        actions_recorded=sum(
            1
            for event in events
            if event.type is EventType.INTENT_RECORDED
            and _data(event).get("mode") == Mode.SHADOW.value
        ),
        calls={c: _total(findings, _finding(c)) for c in CATEGORIES},
        actions={c: len(flagged[c]) for c in CATEGORIES},
        repeated_after_uncertain=_total(
            findings, "would_resolve_unknown_instead_of_executing"
        ),
        busy_waits=_total(findings, "would_wait_for_lease"),
        payload_conflicts=_total(findings, "would_raise_payload_conflict"),
        guard_probe_errors=_total(findings, "guard_probe_failed"),
        invalid_keys=dict(Counter(issue.action_type for issue in issues)),
        examples={c: flagged[c][:EXAMPLES_PER_CATEGORY] for c in CATEGORIES},
        truncated=len(events) == EVENT_LIMIT,
    )
    if probe:
        await _probe_flagged(store, report, findings, flagged, apply=apply)
    report.example_refs = await _refs(store, report.examples)
    return report


async def _refs(
    store: LedgerStore, examples: dict[Category, list[str]]
) -> dict[str, str]:
    refs: dict[str, str] = {}
    for action_id in {a for ids in examples.values() for a in ids}:
        ref = (await store.get(action_id)).external_ref
        if ref is not None:
            refs[action_id] = ref
    return refs


async def _probe_flagged(
    store: LedgerStore,
    report: ShadowReport,
    findings: dict[str, Counter[str]],
    flagged: dict[Category, list[str]],
    *,
    apply: bool,
) -> None:
    to_check = sorted({action for ids in flagged.values() for action in ids})
    checks: dict[str, ProbeCheck] = {}
    applied: Counter[ApplyOutcome] = Counter()
    for action_id in to_check:
        row = await store.get(action_id)
        check = await check_action(store, row)
        checks[action_id] = check
        if apply:
            applied[await apply_check(store, row, check)] += 1
    report.probed = True
    report.checks = {c: _summarise(flagged[c], checks) for c in CATEGORIES}
    report.repeat_calls_now_duplicated = sum(
        findings[action][_finding("repeat_calls")]
        for action in flagged["repeat_calls"]
        if _outcome(checks[action]) == "duplicated"
    )
    report.not_checked = dict(
        Counter(c.skipped for c in checks.values() if c.skipped is not None)
    )
    # Show duplicated actions first: they are the ones worth opening.
    report.examples = {
        c: sorted(flagged[c], key=lambda a: _outcome(checks[a]) != "duplicated")[
            :EXAMPLES_PER_CATEGORY
        ]
        for c in CATEGORIES
    }
    if apply:
        report.applied = Applied(
            committed=applied["committed"],
            failed=applied["failed"],
            needs_human=applied["needs_human"],
            busy=applied["busy"],
        )


def render_report(report: ShadowReport) -> list[str]:
    """The report as lines of plain text."""
    lines = [
        f"Shadow report, {report.period} ({format_time(report.since)} to"
        f" {format_time(report.until)})",
        f"Ledger: {report.ledger}",
        "",
    ]
    if report.truncated:
        lines += [
            f"Note: only the first {EVENT_LIMIT:,} events were read; use a shorter"
            " --since for complete numbers.",
            "",
        ]
    calls, actions = report.calls, report.actions
    if not any(calls.values()) and report.actions_recorded == 0:
        lines.append(
            f"No shadow-mode activity {_during(report.period)}. Is the agent running"
            ' with mode="shadow" and the same ledger (--store or ONCER_STORE) as'
            " this command?"
        )
        return lines + _other(report)
    lines.append(
        f"Oncer recorded {report.actions_recorded:,} new actions in shadow mode"
        " and changed nothing about how they ran."
    )
    if not any(calls.values()):
        lines.append(
            "None of them would have been stopped: no repeat calls, races or"
            " uncertain writes."
        )
        return lines + _other(report)
    lines += ["", "In enforce mode, Oncer would have stopped:"]
    lines += _headline(
        calls["repeat_calls"],
        actions["repeat_calls"],
        "repeat call",
        "The agent called again after the action had already succeeded (or the"
        " record already existed). Each call ran again, so unless the system"
        " rejects duplicates, each one created a duplicate.",
    )
    lines += _headline(
        calls["races"],
        actions["races"],
        "race",
        "A call ran while another call for the same action was still running.",
    )
    uncertain = (
        "The call failed without saying whether it went through (a timeout, a lost"
        " connection), so the agent couldn't know."
    )
    if report.repeated_after_uncertain:
        times = report.repeated_after_uncertain
        how_often = "once" if times == 1 else f"{times:,} times"
        uncertain += (
            f" The agent then called again {how_often}, which may have created"
            " duplicates."
        )
    lines += _headline(
        calls["uncertain_writes"],
        actions["uncertain_writes"],
        "uncertain write",
        uncertain,
    )
    lines += [""] + (_checked(report) if report.probed else _not_probed())
    lines += _examples(report)
    return lines + _other(report)


def _headline(calls: int, actions: int, noun: str, explanation: str) -> list[str]:
    if not calls:
        return []
    plural = noun if calls == 1 else f"{noun}s"
    where = (
        f" (on {actions:,} action{'s' * (actions != 1)})" if actions != calls else ""
    )
    return [f"  {calls:>5,} {plural}{where}", *wrap(explanation, indent=10)]


def _not_probed() -> list[str]:
    return [
        "These numbers say what could have gone wrong. To check what actually",
        "happened, run each action's probe against the real system:",
        "  oncer shadow-report --probe --import yourapp.tools",
        "(--probe needs the actions to store their payload: store_payload=True.)",
    ]


def _checked(report: ShadowReport) -> list[str]:
    assert report.checks is not None and report.not_checked is not None
    lines = ["Checked against the real system with each action's probe:"]
    check_rows = [
        ("", "actions", "duplicated", "one record", "no record", "not checked")
    ]
    labels = {
        "repeat_calls": "repeat calls",
        "races": "races",
        "uncertain_writes": "uncertain writes",
    }
    for category in CATEGORIES:
        check = report.checks[category]
        if check.actions:
            check_rows.append(
                (
                    labels[category],
                    f"{check.actions:,}",
                    f"{check.duplicated:,}",
                    f"{check.one_record:,}",
                    f"{check.no_record:,}",
                    f"{check.not_checked:,}",
                )
            )
    lines += table(check_rows, indent=2, numbers=True)
    if report.calls["repeat_calls"]:
        lines.append(
            f"  Of the {report.calls['repeat_calls']:,} repeat calls,"
            f" {report.repeat_calls_now_duplicated:,} were for actions that now have"
            " duplicate records."
        )
    lines += wrap(
        '"Duplicated" means the probe found more than one matching record; "no'
        ' record" means the write never happened.',
        indent=2,
    )
    if report.not_checked:
        total = sum(report.not_checked.values())
        lines += ["", f"Not checked: {total:,} action{'s' * (total != 1)}, and why:"]
        for reason, count in sorted(report.not_checked.items(), key=lambda i: -i[1]):
            lines += wrap(f"{count:,}: {_SKIP_REASONS[reason]}", indent=2, hang=4)
    if report.applied is not None:
        applied = report.applied
        lines += [
            "",
            f"--apply: moved {_count(applied.committed, 'UNKNOWN action')} to"
            f" COMMITTED and {applied.failed:,} to FAILED;"
            f" {_count(applied.needs_human, 'action')} need a person"
            " (oncer list --status UNKNOWN).",
        ]
        if applied.busy:
            lines.append(
                f"  {applied.busy:,} were running at the time and were left as they"
                " were; run the report again later."
            )
    return lines


def _examples(report: ShadowReport) -> list[str]:
    labels = {
        "repeat_calls": "repeat call",
        "races": "race",
        "uncertain_writes": "uncertain write",
    }
    rows = [
        (
            labels[category],
            action_id,
            f"record {report.example_refs[action_id]}"
            if action_id in report.example_refs
            else "",
        )
        for category in CATEGORIES
        for action_id in report.examples[category]
    ]
    if not rows:
        return []
    return [
        "",
        "Examples (oncer timeline <action_id> shows what happened):",
        *table(rows, indent=2),
    ]


def _other(report: ShadowReport) -> list[str]:
    notes = []
    if report.busy_waits:
        notes.append(
            f"{report.busy_waits:,} calls would have waited for a busy shared resource"
            " (not failures: they would have run once it was free)."
        )
    if report.payload_conflicts:
        notes.append(
            f"{report.payload_conflicts:,} calls reused an action's business keys"
            " with a different payload; enforce mode would refuse them."
        )
    if report.guard_probe_errors:
        notes.append(
            f"{report.guard_probe_errors:,} checks before acting raised an error;"
            " see the warnings in your agent's logs."
        )
    for action_type, count in sorted(report.invalid_keys.items()):
        notes.append(
            f"{count:,} calls to {action_type} had invalid business keys; enforce"
            " mode would refuse them before running."
        )
    if not notes:
        return []
    lines = ["", "Also:"]
    for note in notes:
        lines += wrap(note, indent=2, hang=2)
    return lines


def _during(period: str) -> str:
    return f"in the {period}" if period.startswith("last ") else period


def _count(number: int, noun: str) -> str:
    return f"{number:,} {noun}{'s' * (number != 1)}"


def _summarise(
    action_ids: Sequence[str], checks: dict[str, ProbeCheck]
) -> CategoryCheck:
    outcomes = Counter(_outcome(checks[action_id]) for action_id in action_ids)
    return CategoryCheck(
        actions=len(action_ids),
        duplicated=outcomes["duplicated"],
        one_record=outcomes["one_record"],
        no_record=outcomes["no_record"],
        not_checked=outcomes["not_checked"],
    )


def _outcome(check: ProbeCheck) -> str:
    if check.result is None:
        return "not_checked"
    return {
        "ambiguous": "duplicated",
        "found": "one_record",
        "not_found": "no_record",
    }[check.result.kind]


def _findings_by_action(events: Sequence[ActionEvent]) -> dict[str, Counter[str]]:
    findings: dict[str, Counter[str]] = defaultdict(Counter)
    for event in events:
        if event.type is EventType.SHADOW_FINDING:
            findings[event.action_id][str(_data(event).get("finding"))] += 1
    return findings


def _finding(category: Category) -> str:
    return next(name for name, c in _CATEGORY_OF.items() if c == category)


def _total(findings: dict[str, Counter[str]], name: str) -> int:
    return sum(found[name] for found in findings.values())


def _data(event: ActionEvent) -> dict[str, object]:
    data: object = event.data
    return (
        {str(key): value for key, value in data.items()}
        if isinstance(data, dict)
        else {}
    )
