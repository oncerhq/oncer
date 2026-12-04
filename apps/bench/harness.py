"""Run the benchmark: start the demo CRM, run every scenario with both runners."""

import platform
import shutil
import subprocess
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

import oncer
from apps.bench.drivers import (
    API_RESPONSE_TIMEOUT,
    BROWSER_RESPONSE_TIMEOUT,
    PATIENT_TIMEOUT,
    Driver,
    api_driver,
    browser_driver,
)
from apps.bench.plan import SCENARIOS, FaultPlan, Scenario
from apps.bench.report import Row, summarize
from apps.bench.runners import RUNNERS, Bench, run_scenario
from apps.demo_crm.server import running_crm

_REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class BenchSettings:
    """What to run, and how."""

    runs: int
    seed: int
    fault_rate: float
    browser: bool
    concurrency: int
    scenarios: tuple[str, ...]
    out: Path
    response_timeout: float | None = None
    """Override the driver's response timeout (tests use a short one)."""
    patient_timeout: float = PATIENT_TIMEOUT
    """The client timeout where no timing fault is injected (tests may shorten it)."""

    @property
    def driver_name(self) -> str:
        """ "browser" or "api"."""
        return "browser" if self.browser else "api"

    def selected(self) -> list[Scenario]:
        """The scenarios to run, in table order."""
        return [scenario for scenario in SCENARIOS if scenario.name in self.scenarios]

    # Any: a JSON object of mixed value types, only ever serialised.
    def as_json(self) -> dict[str, Any]:
        """The settings as they go into results.json."""
        return {
            "runs": self.runs,
            "seed": self.seed,
            "fault_rate": self.fault_rate,
            "driver": self.driver_name,
            "concurrency": self.concurrency,
            "scenarios": list(self.scenarios),
        }


async def run_bench(settings: BenchSettings) -> list[Row]:
    """Every selected scenario with the naive runner, then with Oncer."""
    ledger_dir = settings.out / "ledgers"
    shutil.rmtree(ledger_dir, ignore_errors=True)
    ledger_dir.mkdir(parents=True)
    rows = []
    with (
        tempfile.TemporaryDirectory() as crm_dir,
        running_crm(Path(crm_dir) / "crm.db", log_level="critical") as base_url,
    ):
        async with (
            httpx.AsyncClient(base_url=base_url, timeout=10) as admin,
            _driver(settings, base_url) as driver,
        ):
            bench = Bench(
                driver=driver,
                admin=admin,
                base_url=base_url,
                plan=FaultPlan(settings.seed, settings.fault_rate),
                runs=settings.runs,
                concurrency=settings.concurrency,
                ledger_dir=ledger_dir,
                patient_timeout=settings.patient_timeout,
            )
            for scenario in settings.selected():
                for runner in RUNNERS:
                    outcomes = await run_scenario(bench, scenario, runner)
                    rows.append(
                        Row(scenario, runner, summarize(runner, outcomes), outcomes)
                    )
    return rows


@asynccontextmanager
async def _driver(settings: BenchSettings, base_url: str) -> AsyncIterator[Driver]:
    timeout = settings.response_timeout
    if settings.browser:
        sessions = settings.concurrency
        async with browser_driver(
            base_url, sessions, timeout or BROWSER_RESPONSE_TIMEOUT
        ) as driver:
            yield driver
    else:
        async with api_driver(base_url, timeout or API_RESPONSE_TIMEOUT) as driver:
            yield driver


# Any: a JSON object of mixed value types, only ever serialised.
def environment() -> dict[str, Any]:
    """Versions and the git commit, so a table can be traced to its code."""
    return {
        "oncer": oncer.__version__,
        "python": platform.python_version(),
        "platform": platform.platform(terse=True),
        "git_commit": _git("rev-parse", "HEAD"),
        "git_dirty": bool(_git("status", "--porcelain")),
    }


def _git(*args: str) -> str | None:
    try:
        completed = subprocess.run(
            ["git", *args], cwd=_REPO_ROOT, capture_output=True, text=True, check=True
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return completed.stdout.strip()
