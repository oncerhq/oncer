"""Shadow mode through the proxy: every call forwarded and answered as the upstream
answered it; the ledger records what Oncer would have done."""

import gc
import json
import sys
from pathlib import Path

import pytest
from cli_support import CliRunner
from mcp import Client
from mcp.shared.exceptions import MCPError
from mcp_fake_upstream import FakeState, build_server
from mcp_proxy_support import CREATE, PROBE, ledger, proxied
from mcp_types import CallToolResult

from oncer.core.models import Mode
from oncer.mcp_proxy.replies import RESULT_META
from oncer.store.base import LedgerStore

__all__ = ["ledger"]  # the fixture

SHADOWED = {
    **CREATE,
    "probe": PROBE,
    "store_payload": True,
    "inject_key": {"argument": "idempotency_key", "meta": True},
}
REPO = Path(__file__).resolve().parents[2]


def comparable(result: CallToolResult) -> dict[str, object]:
    return result.model_dump(exclude={"meta"})


async def a_shadowed_week(tmp_path: Path, ledger: LedgerStore) -> FakeState:
    """A repeat call, a rejected call and an uncertain write, through the proxy;
    the same calls made directly must get the same answers."""
    calls = [
        (None, "ana@example.com", "Ana"),
        (None, "ana@example.com", "Ana"),  # the model repeats itself
        ("error_before_write", "bia@example.com", ""),
        ("uncertain_error", "caio@example.com", "Caio"),
    ]
    direct_state = FakeState(tmp_path / "direct.db")
    async with (
        proxied(tmp_path, ledger, SHADOWED, mode=Mode.SHADOW) as p,
        Client(build_server(direct_state), cache=None) as direct,
    ):
        for fault, email, name in calls:
            arguments = {"email": email, "name": name}
            for state in (p.state, direct_state):
                state.queue("create_record", fault)
            through = await p.client.call_tool("create_record", arguments)
            expected = await direct.call_tool("create_record", arguments)
            assert comparable(through) == comparable(expected)
            assert through.meta is None or RESULT_META not in through.meta
    assert len(p.state.calls("create_record")) == 4  # nothing blocked
    assert [r.email for r in p.state.records()] == [
        "ana@example.com",
        "ana@example.com",
        "caio@example.com",
    ]
    for call in p.state.calls("create_record"):  # shadow never changes the call
        assert "idempotency_key" not in call["arguments"]  # type: ignore[operator]
        assert "io.oncer/action_id" not in (call["meta"] or {})  # type: ignore[operator]
    return p.state


async def test_shadow_forwards_every_call_and_changes_no_result(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    await a_shadowed_week(tmp_path, ledger)


async def test_shadow_passes_a_timeout_on_as_an_error(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, SHADOWED, mode=Mode.SHADOW) as p:
        p.state.queue("create_record", "drop_after_write")
        with pytest.raises(MCPError, match="Timed out"):
            await p.create("ana@example.com")
    assert len(p.state.records()) == 1


async def test_shadow_report_counts_a_proxy_ledger(
    tmp_path: Path, ledger: LedgerStore, store_url: str, cli: CliRunner
) -> None:
    await a_shadowed_week(tmp_path, ledger)
    report = json.loads(
        (await cli("shadow-report", "--store", store_url, "--json")).out
    )
    assert report["calls"] == {"repeat_calls": 1, "races": 0, "uncertain_writes": 1}
    assert report["actions_recorded"] == 3
    # The repeat call's example names the record its write produced.
    [repeat] = report["examples"]["repeat_calls"]
    assert report["example_refs"][repeat].startswith("r_")


@pytest.mark.slow
async def test_shadow_report_probes_through_the_proxy_config(
    tmp_path: Path, ledger: LedgerStore, store_url: str, cli: CliRunner
) -> None:
    state = await a_shadowed_week(tmp_path, ledger)
    config = tmp_path / "oncer-mcp.toml"
    config.write_text(
        f"""
[upstream]
command = {json.dumps(sys.executable)}
args = [{json.dumps(str(REPO / "tests" / "mcp_fake_upstream.py"))},
        {json.dumps(str(state.path))}]

[[write]]
tool = "create_record"
key = ["email"]
store_payload = true

[write.probe]
tool = "search_records"
arguments = {{ email = "email" }}
results = "results"
match = {{ email = "email" }}
external_ref = "id"
"""
    )
    writes_before = len(state.calls("create_record"))
    # The finished in-process proxy's actions must be gone, as they are for a
    # report run in its own process; otherwise each type looks declared twice.
    gc.collect()
    result = await cli(
        "shadow-report", "--store", store_url, "--probe", "--mcp-config", str(config)
    )
    assert result.code == 0, result.err
    assert "1 repeat call" in result.out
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
    assert report["repeat_calls_now_duplicated"] == 1, report["not_checked"]
    checks = report["checks"]
    assert checks["repeat_calls"]["duplicated"] == 1
    assert checks["uncertain_writes"]["one_record"] == 1  # caio's write landed
    assert len(state.calls("create_record")) == writes_before  # probes only


async def test_mcp_config_problems_are_one_line_errors(
    tmp_path: Path, store_url: str, cli: CliRunner, ledger: LedgerStore
) -> None:
    missing = await cli(
        "shadow-report",
        "--store",
        store_url,
        "--probe",
        "--mcp-config",
        str(tmp_path / "nope.toml"),
    )
    assert (missing.code, missing.err) == (
        1,
        f"oncer: no config file at {tmp_path / 'nope.toml'}\n",
    )
    bad = tmp_path / "bad.toml"
    bad.write_text('[upstream]\ncommand = "/no/such/command"\n')
    unstartable = await cli(
        "shadow-report", "--store", store_url, "--probe", "--mcp-config", str(bad)
    )
    assert unstartable.code == 1
    assert unstartable.err.startswith(
        "oncer: couldn't start the upstream server (/no/such/command): "
    )
    assert len(unstartable.err.splitlines()) == 1
