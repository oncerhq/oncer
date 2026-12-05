"""No scenario may hinge on a race: a probe that runs just as a record turns visible.

This replays each scenario on paper, every fault pattern included, using the same
rules as the code: the demo CRM's faults, the client timeouts and Oncer's executor.
"""

import itertools
from collections.abc import Iterator
from dataclasses import dataclass, field

import pytest

from apps.bench.drivers import API_RESPONSE_TIMEOUT, BROWSER_RESPONSE_TIMEOUT
from apps.bench.plan import SCENARIOS, TIMING_FAULTS, Scenario
from apps.bench.runners import CRASH_LEASE_TTL
from oncer.core.spec import ActionSpec

MARGIN = 0.5  # seconds: closer than this, a busy machine can flip the order
LEASE_MARGIN = 0.2  # seconds between a crashed worker's lease expiring and restart
LAG = 0.25  # seconds a busy machine may add to every timed-out step; it adds up
UNITS = {"api": API_RESPONSE_TIMEOUT, "browser": BROWSER_RESPONSE_TIMEOUT}
ATTEMPTS = 1 + ActionSpec.auto_retry_after_not_found


@dataclass
class Path:
    """When things happen in one Oncer run, in seconds from its first attempt."""

    faulted: tuple[bool, ...]
    saves: list[float] = field(default_factory=list)
    probes: list[float] = field(default_factory=list)
    timeouts: list[float] = field(default_factory=list)


def oncer_paths(scenario: Scenario, unit: float) -> Iterator[Path]:
    """Every way an Oncer run can go: each attempt faulted or not."""
    for faulted in itertools.product((False, True), repeat=ATTEMPTS):
        yield oncer_path(scenario, unit, faulted)


def oncer_path(
    scenario: Scenario, unit: float, faulted: tuple[bool, ...], lag: float = 0.0
) -> Path:
    path = Path(faulted)
    delay = scenario.crm_visibility * unit
    now = 0.0
    for fault_here in faulted:
        path.probes.append(now)  # the check before every attempt
        if any(save + delay <= now for save in path.saves):
            break
        fault = scenario.fault if fault_here else None
        started = now
        if fault != "drop_before_save":
            path.saves.append(started)
        if fault is None:
            break
        answered = started + unit + lag if fault in TIMING_FAULTS else started
        if fault in TIMING_FAULTS:
            path.timeouts.append(answered)
        # Oncer doesn't trust "not found" until its wait has passed since the attempt.
        now = max(answered, started + scenario.oncer_visibility * unit)
        path.probes.append(now)
        if any(save + delay <= now for save in path.saves):
            break
    return path


def visible_at(scenario: Scenario, unit: float, path: Path) -> list[float]:
    # With no delay a record is visible once saved, before the CRM answers or
    # hangs: the order is causal, not a race.
    if scenario.crm_visibility == 0:
        return []
    return [save + scenario.crm_visibility * unit for save in path.saves]


def knife_edges(scenario: Scenario, unit: float) -> list[str]:
    edges = []
    for path in oncer_paths(scenario, unit):
        moments = [("probe", t) for t in path.probes]
        moments += [("timeout", t) for t in path.timeouts]
        for visible in visible_at(scenario, unit, path):
            for kind, at in moments:
                if abs(visible - at) < MARGIN:
                    edges.append(
                        f"faults {path.faulted}: visible at {visible:.2f}s,"
                        f" {kind} at {at:.2f}s"
                    )
    return edges


FAULT_SCENARIOS = [s for s in SCENARIOS if s.kind == "fault"]


@pytest.mark.parametrize("driver", UNITS)
@pytest.mark.parametrize("scenario", FAULT_SCENARIOS, ids=lambda s: s.name)
def test_no_probe_or_timeout_lands_near_a_record_turning_visible(
    scenario: Scenario, driver: str
) -> None:
    assert knife_edges(scenario, UNITS[driver]) == []


@pytest.mark.parametrize("driver", UNITS)
@pytest.mark.parametrize("scenario", FAULT_SCENARIOS, ids=lambda s: s.name)
def test_late_steps_dont_change_the_outcome(scenario: Scenario, driver: str) -> None:
    # Each step's lateness adds up over the attempts, so a margin that holds for
    # one probe can be used up by the third.
    unit = UNITS[driver]
    for faulted in itertools.product((False, True), repeat=ATTEMPTS):
        on_time = oncer_path(scenario, unit, faulted)
        late = oncer_path(scenario, unit, faulted, lag=LAG)
        assert seen(scenario, unit, late) == seen(scenario, unit, on_time), faulted


def seen(scenario: Scenario, unit: float, path: Path) -> list[bool]:
    """For each probe, whether a saved record was visible to it."""
    delay = scenario.crm_visibility * unit
    return [any(save + delay <= probe for save in path.saves) for probe in path.probes]


def test_the_misconfigured_wait_misses_every_record() -> None:
    # The row exists to show what a wait shorter than the system's delay does.
    [misconfigured] = [s for s in SCENARIOS if s.misconfigured]
    for unit in UNITS.values():
        every_fault = oncer_path(misconfigured, unit, (True, True, True))
        assert len(every_fault.saves) == ATTEMPTS
        assert visible_at(misconfigured, unit, every_fault)[0] > max(every_fault.probes)


def test_a_restarted_run_starts_well_after_the_crashed_lease_expires() -> None:
    # The other kinds probe nothing timed: repeats and races run without faults.
    assert {s.kind for s in SCENARIOS} - {"fault"} == {"repeat", "race", "crash"}
    assert CRASH_LEASE_TTL * 1.5 - CRASH_LEASE_TTL >= LEASE_MARGIN
