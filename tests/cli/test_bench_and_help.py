"""`oncer bench` from a checkout or not, and what `oncer --help` ends with."""

from pathlib import Path

import pytest

from oncer.cli import main
from oncer.cli.bench import CLONE_HINT, find_checkout, run_bench

REPO = Path(__file__).resolve().parents[2]


def test_bench_outside_a_checkout_says_how_to_get_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert find_checkout(tmp_path) is None
    assert run_bench([], start=tmp_path) == 1
    assert capsys.readouterr().err == CLONE_HINT + "\n"
    assert "git clone https://github.com/oncerhq/oncer" in CLONE_HINT


def test_bench_finds_the_checkout_from_a_subfolder_and_passes_arguments(
    capfd: pytest.CaptureFixture[str],
) -> None:
    assert find_checkout(REPO / "docs") == REPO
    assert run_bench(["--help"], start=REPO / "docs") == 0
    assert "python -m apps.bench" in capfd.readouterr().out


def test_oncer_bench_passes_every_argument_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[str]] = []
    monkeypatch.setattr("oncer.cli.run_bench", lambda args: seen.append(args) or 0)
    assert main(["bench", "--runs", "5", "--browser"]) == 0
    assert seen == [["--runs", "5", "--browser"]]


def test_help_ends_with_the_docs_and_the_contact(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        main(["--help"])
    out = capsys.readouterr().out
    assert out.rstrip().endswith(
        "Oncer is open source (Apache-2.0). Running agents in production? jay@oncer.dev"
    )
    assert "Docs: https://docs.oncer.dev" in out
    for command in ("demo", "bench", "timeline", "mcp-proxy"):
        assert f"    {command}" in out
