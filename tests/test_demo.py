"""`oncer demo`: three ways to make the same call, and the timeline it leaves."""

import asyncio
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from cli_support import CliRunner

from oncer import demo
from oncer.demo import Contact, DemoCrm, Mode, Timing

FAST = Timing(response_timeout=0.01, search_delay=0.02, search_wait=0.1)
# The check-then-retry search runs right after the timeout: far inside a long delay.
LONG_DELAY = Timing(response_timeout=0.01, search_delay=60.0, search_wait=61.0)

EXPECTED: dict[Mode, list[str]] = {
    "naive": [
        "Naive retry: on a timeout, call again.",
        "",
        "  create contact   no reply after 0.01s",
        "  retry            saved as c_2",
        "",
        "  Records for ana@example.com: 2 (c_1, c_2) <- duplicate",
    ],
    "check-then-retry": [
        "Check, then retry: on a timeout, search first, then call again.",
        "",
        "  create contact   no reply after 0.01s",
        "  check CRM        not found",
        "  retry            saved as c_2",
        "",
        "  Records for ana@example.com: 2 (c_1, c_2) <- duplicate."
        ' "Not found" was wrong.',
    ],
    "oncer": [
        "With Oncer: on a timeout, wait until search can see it, then check.",
        "",
        "  create contact   no reply after 0.01s -> can't tell yet, not retrying",
        "  wait             0.1s, as search lags 0.02s behind saves",
        "  check CRM        found c_1",
        "  result           COMMITTED (c_1)",
        "",
        "  It happened. Records for ana@example.com: 1",
        "",
        "See what happened: oncer timeline last --demo",
    ],
}


@pytest.fixture(autouse=True)
def temp_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The demo ledger goes under the system temp folder: make that one ours."""
    folder = tmp_path / "tmp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ONCER_STORE", raising=False)
    return folder


@pytest.mark.parametrize(
    ("mode", "timing"),
    [("naive", FAST), ("check-then-retry", LONG_DELAY), ("oncer", FAST)],
)
@pytest.mark.parametrize("repeat", range(3))
async def test_each_mode_tells_the_same_story_every_run(
    mode: Mode, timing: Timing, repeat: int, capsys: pytest.CaptureFixture[str]
) -> None:
    await demo.run_demo(mode, timing)
    assert capsys.readouterr().out.splitlines() == EXPECTED[mode]


async def test_check_then_retry_skips_the_retry_once_search_shows_the_record(
    capsys: pytest.CaptureFixture[str],
) -> None:
    await demo.run_demo("check-then-retry", Timing(0.05, 0.0, 0.0))
    out = capsys.readouterr().out
    assert "check CRM        found c_1" in out and "already saved as c_1" in out
    assert "Records for ana@example.com: 1" in out and "wrong" not in out


async def test_only_the_oncer_run_writes_a_ledger_and_it_is_fresh_each_time(
    temp_folder: Path, tmp_path: Path, cli: CliRunner
) -> None:
    await demo.run_demo("naive", FAST)
    assert not demo.demo_ledger_path().exists()
    for _ in range(2):
        await demo.run_demo("oncer", FAST)
    assert demo.demo_ledger_path().parent == temp_folder / "oncer-demo"
    listed = await cli("list", "--store", str(demo.demo_ledger_path()))
    assert listed.out.count("crm.create_contact") == 1
    left = await asyncio.to_thread(lambda: sorted(p.name for p in tmp_path.iterdir()))
    assert left == ["tmp"]  # no ./oncer.db


def test_the_crm_search_lags_behind_saves() -> None:
    clock = [100.0]
    crm = DemoCrm(Timing(search_delay=1.0), now=lambda: clock[0])
    crm.creates = 1  # past the first, timed-out call
    contact = Contact(name="Ana", email="ana@example.com")
    assert asyncio.run(crm.create(contact)) == "c_1"
    assert crm.search(contact.email) == [] and crm.ids(contact.email) == ["c_1"]
    clock[0] += 1.0
    assert crm.search(contact.email) == ["c_1"]
    assert crm.search("other@example.com") == []


async def test_timeline_last_demo_shows_the_oncer_run(cli: CliRunner) -> None:
    missing = await cli("timeline", "last", "--demo")
    assert (missing.code, missing.err) == (
        1,
        "oncer: no demo ledger yet: run oncer demo first\n",
    )
    await demo.run_demo("oncer", FAST)
    shown = await cli("timeline", "last", "--demo")
    assert shown.code == 0, shown.err
    assert "Status:       COMMITTED" in shown.out
    assert "Status IN_FLIGHT -> UNKNOWN" in shown.out
    assert "Probe: found the record (ref c_1)" in shown.out
    for detail in ("Keys:", "Created:", "Updated:"):  # brief: it fits the GIF
        assert detail not in shown.out
    full = await cli("timeline", "last", "--store", str(demo.demo_ledger_path()))
    assert "Keys:" in full.out and "Created:" in full.out
    both = await cli("timeline", "last", "--demo", "--store", "x.db")
    assert both.code == 1 and "leave out --store" in both.err


async def test_oncer_demo_runs_from_the_cli(cli: CliRunner) -> None:
    ran = await cli("demo", "--naive")
    assert ran.code == 0
    assert (
        ran.out.splitlines()[-1]
        == "  Records for ana@example.com: 2 (c_1, c_2) <- duplicate"
    )
    with pytest.raises(SystemExit) as clash:
        await cli("demo", "--naive", "--check-then-retry")
    assert clash.value.code == 2


def test_the_demo_runs_as_a_module_quietly() -> None:
    finished = subprocess.run(
        [sys.executable, "-m", "oncer.demo"],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert "Records for ana@example.com: 1" in finished.stdout
    assert finished.stderr == ""  # no log noise
