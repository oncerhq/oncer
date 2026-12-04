"""The scenarios, and the seeded plan that decides which calls get a fault."""

import random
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
    """Oncer deliberately set up wrong; left out of the summary line."""

    @property
    def timing_fault(self) -> bool:
        """Whether this scenario's fault relies on the client's short timeout."""
        return self.fault in TIMING_FAULTS


# Table order: the no-fault rows first, the misconfigured row last.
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
        "visibility_delay_short",
        "Misconfigured: search wait shorter than the system's delay",
        "fault",
        "drop_response",
        crm_visibility=2.0,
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


def fault_params(fault: SaveFault, response_timeout: float) -> dict[str, str]:
    """The demo CRM query parameters that inject `fault` into one request."""
    if fault == "slow_save":
        return {"slow_save": str(response_timeout * 3)}
    return {fault: "true"}
