"""`oncer bench` from a checkout or not, `--version`, help, and a missing extra."""

import importlib.util
from pathlib import Path

import pytest

import oncer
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


def test_bench_help_outside_a_checkout_shows_usage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for flag in ("--help", "-h"):
        assert run_bench([flag], start=tmp_path) == 0
        out, err = capsys.readouterr()
        assert out.startswith("usage: oncer bench")
        assert CLONE_HINT not in out + err


def test_version_prints_the_package_version(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exited:
        main(["--version"])
    assert exited.value.code == 0
    assert capsys.readouterr().out == f"oncer {oncer.__version__}\n"


@pytest.mark.parametrize(
    ("argv", "command"),
    [
        (["mcp-proxy", "--config", "missing.toml"], "oncer mcp-proxy"),
        (
            ["shadow-report", "--probe", "--mcp-config", "missing.toml"],
            "oncer shadow-report --mcp-config",
        ),
    ],
)
def test_mcp_commands_without_the_extra_say_how_to_install_it(
    argv: list[str],
    command: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *rest: None if name == "mcp" else real_find_spec(name, *rest),
    )
    assert main(argv) == 1
    out, err = capsys.readouterr()
    assert out == ""
    # Said before the config is read: missing.toml doesn't exist.
    assert err == f"{command} needs the mcp extra: pip install 'oncer[mcp]'\n"
