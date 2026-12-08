"""The scenarios, and the seeded plan that decides which calls get a fault."""

import random
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

SaveFault = Literal[
    "drop_response", "error_after_commit", "slow_save", "drop_before_save"
]
ScenarioKind = Literal["fault", "repeat", "race", "crash"]
CrashPoint = Literal["before_request", "after_save"]

RACING_AGENTS = 5
TIMING_FAULTS: frozenset[SaveFault] = frozenset(
    {"drop_response", "slow_save", "drop_before_save"}
)
"""Faults that work by making the client wait past its timeout."""


@dataclass(frozen=True)
class Scenario:
    """One row pair of the table.

    Delays are in units of the driver's response timeout, so the API and browser
    runs keep the same timing relationships.
    """

    name: str
    label: str
    kind: ScenarioKind
    fault: SaveFault | None = None
    crm_visibility: float = 0.0
    oncer_visibility: float = 0.0
    misconfigured: bool = False
    """Oncer deliberately set up wrong."""
    configuration_check: bool = False
    """Shown only beside the misconfigured row, as the same system set up right;
    like it, left out of the summary line and the main table."""

    shares_faults_with: str | None = None
    """Draw faults from this scenario's plan, so a pair meets the same faults."""

    @property
    def fault_plan(self) -> str:
        """The name the fault plan draws this scenario's faults under."""
        return self.shares_faults_with or self.name

    @property
    def headline(self) -> bool:
        """Whether the row counts towards the summary line and the main table."""
        return not (self.misconfigured or self.configuration_check)

    @property
    def timing_fault(self) -> bool:
        """Whether this scenario's fault relies on the client's short timeout."""
        return self.fault in TIMING_FAULTS


# Table order: the no-fault rows first, then the faults; the misconfiguration pair
# (the same system with the wait set right, then too short) comes last.
SCENARIOS: tuple[Scenario, ...] = (
    Scenario("repeat_call", "Agent repeats the call after success", "repeat"),
    Scenario("race", f"{RACING_AGENTS} agents race on one action", "race"),
    Scenario("drop_response", "Response lost after save", "fault", "drop_response"),
    Scenario(
        "error_after_commit",
        "Error returned after save",
        "fault",
        "error_after_commit",
    ),
    Scenario("slow_save", "Save slower than timeout", "fault", "slow_save"),
    Scenario(
        "drop_before_save", "Request lost before save", "fault", "drop_before_save"
    ),
    Scenario("crash", "Crash mid-call, then restart", "crash"),
    Scenario(
        "visibility_delay",
        "Search lags behind saves",
        "fault",
        "drop_response",
        crm_visibility=2.0,
        oncer_visibility=3.0,
    ),
    Scenario(
        "visibility_delay_long",
        "Search wait longer than the system's delay",
        "fault",
        "drop_response",
        # The misconfigured row's system, with the wait set right: the probe runs a
        # full timeout after the record turns visible.
        crm_visibility=8.0,
        oncer_visibility=9.0,
        configuration_check=True,
        shares_faults_with="visibility_delay_short",
    ),
    Scenario(
        "visibility_delay_short",
        "Misconfigured: search wait shorter than the system's delay",
        "fault",
        "drop_response",
        # Oncer waits from the end of each call, so with every call timing out its
        # last probe runs 6 timeouts in (three calls, each a timeout plus the wait).
        # The record turns visible 2 timeouts after that, so every probe misses
        # even when each late step adds up: nearer, the outcome depends on how busy
        # the machine is.
        crm_visibility=8.0,
        oncer_visibility=1.0,
        misconfigured=True,
    ),
)
SCENARIO_NAMES = tuple(scenario.name for scenario in SCENARIOS)


@dataclass(frozen=True)
class FaultPlan:
    """Which calls fail, decided per (scenario, run, call) from the seed alone.

    Both runners read the same plan, so the nth create call of a run meets the
    same fault whichever runner makes it.
    """

    seed: int
    rate: float

    def fires(self, scenario: str, run: int, call: int) -> bool:
        """Whether the `call`th create call (from 1) of this run gets the fault."""
        return self._random(scenario, run, call).random() < self.rate

    def crash_point(self, scenario: str, run: int) -> CrashPoint:
        """Where a crashing run dies: before its request, or after the save."""
        if self._random(scenario, run, "crash").random() < 0.5:
            return "before_request"
        return "after_save"

    def _random(self, scenario: str, run: int, call: int | str) -> random.Random:
        # A string seed is hashed with SHA-512: stable across processes and runs.
        return random.Random(f"{self.seed}:{scenario}:{run}:{call}")


class InjectedFaults(dict[str, str]):
    """One call's fault query parameters, and whether the call is meant to time out.

    Only such calls get the short client timeout; any other timeout is unplanned.
    """

    def __init__(self, params: Mapping[str, str], *, planned_timeout: bool) -> None:
        super().__init__(params)
        self.planned_timeout = planned_timeout


def planned_timeout(faults: Mapping[str, str]) -> bool:
    """Whether a call with these faults is meant to time out."""
    return isinstance(faults, InjectedFaults) and faults.planned_timeout


def fault_params(fault: SaveFault, response_timeout: float) -> InjectedFaults:
    """The demo CRM query parameters that inject `fault` into one request."""
    timing = fault in TIMING_FAULTS
    if fault == "slow_save":
        params = {"slow_save": str(response_timeout * 3)}
    else:
        params = {fault: "true"}
    return InjectedFaults(params, planned_timeout=timing)
