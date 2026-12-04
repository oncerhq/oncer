"""`python -m oncer.demo`: the first thing a new user runs."""

import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from oncer import demo


def test_the_demo_tells_the_whole_story(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(demo, "VISIBILITY_DELAY", 0.05)
    ledgers = tmp_path / "ledgers"
    ledgers.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(ledgers))

    demo.main(["--no-pause"])
    out = capsys.readouterr().out

    assert "in the CRM: 2   <- duplicate" in out
    with_oncer = out.split("2. With Oncer")[1]
    assert with_oncer.count("in the CRM: 1") == 2
    assert "timed out" in with_oncer and "Status UNKNOWN -> COMMITTED" in with_oncer
    assert "Result: COMMITTED (external ref c_1)" in with_oncer
    assert "Result: COMMITTED, from the ledger; CRM calls made: 0" in with_oncer
    assert list(ledgers.iterdir()) == []  # the temporary ledger is gone
    assert list(tmp_path.iterdir()) == [ledgers]  # and no oncer.db was left behind


def test_the_demo_runs_as_a_module() -> None:
    finished = subprocess.run(
        [sys.executable, "-m", "oncer.demo", "--no-pause"],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert "CRM calls made: 0" in finished.stdout
    assert finished.stderr == ""
