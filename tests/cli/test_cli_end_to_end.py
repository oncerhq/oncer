"""The real `oncer` entry points, and shadow-report --probe against the demo CRM."""

import asyncio
import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from cli_support import CliRunner
from crm_shadow_actions import NEXT_FAULTS, create_opportunity_in_shadow

import oncer
from apps.demo_crm.client import NewOpportunity
from oncer import config

pytestmark = pytest.mark.slow


@pytest.fixture(autouse=True)
def clean_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("ONCER_STORE", raising=False)
    monkeypatch.delenv("ONCER_MODE", raising=False)
    yield
    oncer.configure()
    NEXT_FAULTS.clear()


def run(
    *argv: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv), capture_output=True, text=True, timeout=60, check=False, env=env
    )


async def test_console_script_and_module_run_the_same_cli(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'l.db'}"
    oncer.configure(store=url)
    action = oncer.wrap(lambda a: a, type="x.y", keys=lambda a: {"a": a})
    done = await action.run(1)
    await config.close_current_store()

    script = Path(sys.executable).with_name("oncer")
    listed = await asyncio.to_thread(run, str(script), "list", "--store", url)
    assert listed.returncode == 0, listed.stderr
    assert done.action_id in listed.stdout
    module = await asyncio.to_thread(
        run,
        sys.executable,
        "-m",
        "oncer.cli",
        "timeline",
        done.action_id,
        "--store",
        url,
    )
    assert module.returncode == 0, module.stderr
    assert "Attempt 1 succeeded" in module.stdout
    missing = await asyncio.to_thread(
        run, str(script), "timeline", "act_x", "--store", url
    )
    assert (missing.returncode, missing.stderr) == (
        1,
        "oncer: no action act_x in this ledger\n",
    )
    usage = await asyncio.to_thread(run, str(script))
    assert usage.returncode == 2


async def test_probe_counts_match_what_is_really_in_the_crm(
    crm: str, tmp_path: Path, cli: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ONCER_TEST_CRM_URL", crm)
    url = f"sqlite:///{tmp_path / 'l.db'}"
    oncer.configure(store=url)

    async def call(email: str, **faults: str) -> None:
        if faults:
            NEXT_FAULTS[email] = faults
        try:
            await create_opportunity_in_shadow(NewOpportunity(name="x", email=email))
        except httpx.HTTPError:
            pass  # in shadow mode the caller sees the CRM's own error

    for i in range(3):  # the agent repeats calls that already succeeded
        await call(f"repeat{i}@example.com")
        await call(f"repeat{i}@example.com")
    await call("lost-answer@example.com", drop_response="true")
    await call("retried@example.com", drop_response="true")
    await call("retried@example.com")  # the agent tries again after a timeout
    await call("never-saved@example.com", drop_before_save="true")
    await call("error-after-save@example.com", error_after_commit="true")
    await config.close_current_store()

    result = await cli(
        "shadow-report",
        "--store",
        url,
        "--probe",
        "--import",
        "crm_shadow_actions",
        "--json",
    )
    assert result.code == 0, result.err
    numbers = json.loads(result.out)

    emails = [f"repeat{i}@example.com" for i in range(3)] + [
        "lost-answer@example.com",
        "retried@example.com",
        "never-saved@example.com",
        "error-after-save@example.com",
    ]
    async with httpx.AsyncClient(base_url=crm) as http:
        in_crm = {
            email: len(
                (await http.get("/api/opportunities", params={"email": email})).json()
            )
            for email in emails
        }
    duplicated = sorted(email for email, count in in_crm.items() if count > 1)
    assert duplicated == [
        "repeat0@example.com",
        "repeat1@example.com",
        "repeat2@example.com",
        "retried@example.com",
    ]
    assert numbers["checks"]["repeat_calls"] == {
        "actions": 3,
        "duplicated": 3,
        "one_record": 0,
        "no_record": 0,
        "not_checked": 0,
    }
    assert numbers["checks"]["uncertain_writes"] == {
        "actions": 4,
        "duplicated": 1,  # retried
        "one_record": 2,  # lost-answer, error-after-save
        "no_record": 1,  # never-saved
        "not_checked": 0,
    }
    assert in_crm.get("never-saved@example.com", 0) == 0
    assert numbers["repeat_calls_now_duplicated"] == 3
