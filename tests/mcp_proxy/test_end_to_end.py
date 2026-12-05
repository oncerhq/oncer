"""The real thing: an MCP client launches `oncer mcp-proxy` over stdio, which
launches the fake upstream as its own process."""

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import pytest
from cli_support import CliRunner
from mcp import Client, StdioServerParameters
from mcp_fake_upstream import FakeState
from mcp_proxy_support import GUARD, oncer_line, status
from mcp_types import CallToolResult

pytestmark = pytest.mark.slow

REPO = Path(__file__).resolve().parents[2]
PROBE_TABLE = """
[write.probe]
tool = "search_records"
arguments = { email = "email" }
results = "results"
match = { email = "email" }
external_ref = "id"
"""


def write_config(tmp_path: Path, state: FakeState, *, probe: bool) -> Path:
    path = tmp_path / "oncer-mcp.toml"
    path.write_text(
        f"""
[upstream]
command = {json.dumps(sys.executable)}
args = [{json.dumps(str(REPO / "tests" / "mcp_fake_upstream.py"))},
        {json.dumps(str(state.path))}]

[[write]]
tool = "create_record"
key = ["email"]
external_ref = "id"
timeout = 1.0
visibility_delay = 0.2
store_payload = true
"""
        + (PROBE_TABLE if probe else "")
    )
    return path


@asynccontextmanager
async def through_proxy(
    config: Path,
    store_url: str,
    *extra: str,
    mode: Literal["auto", "legacy"] = "auto",
) -> AsyncIterator[Client]:
    command = StdioServerParameters(
        command=sys.executable,
        args=["-m", "oncer.cli", "mcp-proxy", "--config", str(config)]
        + ["--store", store_url, *extra],
        cwd=str(REPO),
    )
    async with Client(command, cache=None, mode=mode) as client:
        yield client


async def create(client: Client, email: str) -> CallToolResult:
    result = await client.call_tool("create_record", {"email": email, "name": "Ana"})
    assert isinstance(result, CallToolResult)
    return result


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_a_model_style_repeat_writes_once(
    tmp_path: Path, store_url: str, mode: Literal["auto", "legacy"]
) -> None:
    state = FakeState(tmp_path / "crm.db")
    config = write_config(tmp_path, state, probe=True)
    async with through_proxy(config, store_url, mode=mode) as client:
        tools = [t.name for t in (await client.list_tools()).tools]
        first = await create(client, "ana@example.com")
        again = await create(client, "ana@example.com")
    assert "create_record" in tools and not any(t.startswith("oncer") for t in tools)
    assert status(first)["status"] == status(again)["status"] == "COMMITTED"
    assert oncer_line(again).startswith(f"{GUARD} this write was already done earlier")
    assert len(state.records()) == 1


async def test_a_lost_response_then_a_repeat_writes_once(
    tmp_path: Path, store_url: str
) -> None:
    state = FakeState(tmp_path / "crm.db")
    state.queue("create_record", "drop_after_write")
    config = write_config(tmp_path, state, probe=True)
    async with through_proxy(config, store_url) as client:
        first = await create(client, "ana@example.com")
        again = await create(client, "ana@example.com")
    assert status(first)["status"] == "COMMITTED"
    assert "a check of the system found it" in oncer_line(first)
    assert oncer_line(again).startswith(f"{GUARD} this write was already done earlier")
    assert len(state.calls("create_record")) == 1
    assert len(state.records()) == 1


async def test_no_probe_means_a_person_decides_and_nothing_is_resent(
    tmp_path: Path, store_url: str, cli: CliRunner
) -> None:
    state = FakeState(tmp_path / "crm.db")
    state.queue("create_record", "drop_after_write")
    config = write_config(tmp_path, state, probe=False)
    async with through_proxy(config, store_url) as client:
        first = await create(client, "ana@example.com")
        again = await create(client, "ana@example.com")
    action = status(first)["action_id"]
    assert status(first)["needs_human"] is True
    assert f"oncer resolve {action} --committed (or --failed) --by NAME" in (
        oncer_line(first)
    )
    assert status(again)["status"] == "UNKNOWN"
    assert len(state.calls("create_record")) == 1

    resolved = await cli(
        "resolve", str(action), "--committed", "--by", "jay", "--store", store_url
    )
    assert resolved.code == 0, resolved.err
    async with through_proxy(config, store_url) as client:
        after = await create(client, "ana@example.com")
    assert status(after)["status"] == "COMMITTED"
    assert len(state.calls("create_record")) == 1


async def test_shadow_forwards_everything_and_the_report_matches(
    tmp_path: Path, store_url: str, cli: CliRunner
) -> None:
    state = FakeState(tmp_path / "crm.db")
    state.queue("create_record", None, None, "uncertain_error")
    config = write_config(tmp_path, state, probe=True)
    async with through_proxy(config, store_url, "--shadow") as client:
        first = await create(client, "ana@example.com")
        again = await create(client, "ana@example.com")
        uncertain = await create(client, "caio@example.com")
    assert first.meta is None or "io.oncer/result" not in first.meta
    assert (first.is_error, again.is_error, uncertain.is_error) == (False, False, True)
    assert len(state.calls("create_record")) == 3
    assert len(state.records()) == 3

    report = json.loads(
        (
            await cli(
                "shadow-report",
                "--store",
                store_url,
                "--probe",
                "--mcp-config",
                str(config),
                "--json",
            )
        ).out
    )
    assert report["calls"] == {"repeat_calls": 1, "races": 0, "uncertain_writes": 1}
    assert report["repeat_calls_now_duplicated"] == 1
    assert report["checks"]["uncertain_writes"]["one_record"] == 1


async def run_proxy(*args: str) -> tuple[int | None, str, str]:
    """`oncer mcp-proxy ARGS` with no client: it starts, then sees stdin close."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "oncer.cli",
        "mcp-proxy",
        *args,
        cwd=REPO,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(process.communicate(), 30)
    return process.returncode, out.decode(), err.decode()


async def test_startup_problems_exit_with_one_line(tmp_path: Path) -> None:
    state = FakeState(tmp_path / "crm.db")
    config = write_config(tmp_path, state, probe=True)
    misspelt = tmp_path / "misspelt.toml"
    misspelt.write_text(
        config.read_text().replace('"create_record"', '"create_recrod"')
    )
    (tmp_path / "dir.db").mkdir()
    cases = [
        (misspelt, str(tmp_path / "l.db"), "oncer: the upstream offers no tool named"),
        (config, str(tmp_path / "dir.db"), "oncer: can't open the ledger at "),
        (config, "mysql://u:hunter2@db/x", "oncer: unsupported store URL"),
    ]
    for path, store, start in cases:
        code, out, err = await run_proxy("--config", str(path), "--store", store)
        assert code == 1
        assert out == ""  # stdout belongs to the protocol
        assert len(err.splitlines()) == 1, err
        assert err.startswith(start), err
        assert "hunter2" not in err
    assert not (tmp_path / "l.db").exists()  # no ledger for a config that failed


@pytest.mark.parametrize(
    ("flag", "line"),
    [
        ((), "oncer mcp-proxy: enforcing (ledger: {path})"),
        (
            ("--shadow",),
            "oncer mcp-proxy: SHADOW MODE: observing only, nothing is blocked"
            " (ledger: {path})",
        ),
    ],
)
async def test_the_mode_is_announced_on_stderr(
    tmp_path: Path, flag: tuple[str, ...], line: str
) -> None:
    config = write_config(tmp_path, FakeState(tmp_path / "crm.db"), probe=True)
    ledger = tmp_path / "l.db"
    code, out, err = await run_proxy(
        "--config", str(config), "--store", str(ledger), *flag
    )
    assert (code, out) == (0, "")
    assert line.format(path=ledger.resolve()) in err.splitlines()
