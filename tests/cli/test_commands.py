"""`oncer list`, `timeline`, `resolve`, `recover`, and how commands find the ledger."""

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from cli_support import CliRunner, opened
from pydantic import BaseModel
from secret_samples import SECRETS

import oncer
from oncer.core.models import ListFilter
from oncer.store.base import LedgerStore
from oncer.store.sqlite import SqliteStore

PHONE = "+55 11 99999-0000"


@pytest.fixture(autouse=True)
def clean_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("ONCER_STORE", raising=False)
    monkeypatch.delenv("ONCER_MODE", raising=False)
    yield
    oncer.configure()


class Contact(BaseModel):
    email: str
    phone: str = ""


async def committed_and_unknown(store: LedgerStore) -> tuple[str, str]:
    """One COMMITTED action and one UNKNOWN that needs a person (no probe)."""

    async def save(contact: Contact) -> str:
        if contact.email.startswith("lost"):
            raise TimeoutError(f"no response for {contact.phone}")
        return "c_1"

    action = oncer.wrap(
        save,
        type="crm.create_contact",
        keys=lambda contact: {"email": contact.email},
        external_ref=str,
        sensitive_fields=["phone"],
        store_payload=True,
        store=store,
    )
    done = await action.run(Contact(email="ana@example.com"))
    lost = await action.run(Contact(email="lost@example.com", phone=PHONE))
    return done.action_id, lost.action_id


async def test_list_timeline_and_resolve_round_trip(
    store_url: str, cli: CliRunner
) -> None:
    async with opened(store_url) as store:
        done, lost = await committed_and_unknown(store)

    listed = await cli("list", "--store", store_url)
    assert listed.code == 0
    lines = listed.out.splitlines()
    assert lines[0].split() == [
        "CREATED",
        "STATUS",
        "MODE",
        "TYPE",
        "ATTEMPTS",
        "REF",
        "ACTION",
        "ID",
    ]
    assert any(
        done in line and "COMMITTED" in line and "enforce" in line and "c_1" in line
        for line in lines
    )
    assert any(lost in line and "UNKNOWN (needs a person)" in line for line in lines)

    unknown = await cli("list", "--store", store_url, "--status", "UNKNOWN")
    assert lost in unknown.out and done not in unknown.out

    timeline = await cli("timeline", lost, "--store", store_url)
    assert timeline.code == 0
    assert f"{lost}  crm.create_contact  (enforce mode)" in timeline.out
    assert "Status:       UNKNOWN (needs a person)" in timeline.out
    assert "Attempt 1 started" in timeline.out
    assert "(outcome unclear)" in timeline.out
    assert "Needs a person: no probe declared" in timeline.out
    assert f"oncer resolve {lost} --committed (or --failed) --by" in timeline.out

    resolved = await cli(
        "resolve",
        lost,
        "--committed",
        "--by",
        "jay",
        "--note",
        "saw it in the CRM",
        "--store",
        store_url,
    )
    assert (resolved.code, resolved.out) == (
        0,
        f"{lost} is now COMMITTED (resolved by jay).\n",
    )
    after = await cli("timeline", lost, "--store", store_url)
    assert "Status:       COMMITTED" in after.out
    assert "Resolved by:  human:jay" in after.out
    assert 'Resolved by jay as committed: "saw it in the CRM"' in after.out
    nothing = await cli("list", "--store", store_url, "--status", "UNKNOWN")
    assert nothing.out == "No actions match.\n"


async def test_resolve_failed_and_the_json_views(
    store_url: str, cli: CliRunner
) -> None:
    async with opened(store_url) as store:
        done, lost = await committed_and_unknown(store)

    listed = json.loads((await cli("list", "--json", "--store", store_url)).out)
    flags = {row["action_id"]: row["needs_human"] for row in listed}
    assert flags == {done: False, lost: True}

    failed = await cli("resolve", lost, "--failed", "--by", "jay", "--store", store_url)
    assert failed.out == f"{lost} is now FAILED (resolved by jay).\n"

    story = json.loads(
        (await cli("timeline", lost, "--json", "--store", store_url)).out
    )
    assert story["action"]["status"] == "FAILED"
    assert story["needs_human"] is False
    assert story["events"][-2]["type"] == "human_resolved"
    assert story["events"][-2]["text"] == "Resolved by jay as failed"


async def test_list_filters(tmp_path: Path, cli: CliRunner) -> None:
    url = f"sqlite:///{tmp_path / 'l.db'}"
    async with opened(url) as store:
        await committed_and_unknown(store)
        await oncer.wrap(
            lambda: "n_1", type="crm.add_note", keys=lambda: {"n": 1}, store=store
        ).run()

    by_type = await cli("list", "--store", url, "--type", "crm.add_note")
    assert len(by_type.out.splitlines()) == 2
    recent = await cli("list", "--store", url, "--since", "1h")
    assert len(recent.out.splitlines()) == 4
    future = await cli("list", "--store", url, "--since", "2999-01-01")
    assert future.out == "No actions match.\n"
    limited = await cli("list", "--store", url, "--limit", "2")
    assert limited.out.splitlines()[-1] == (
        "(showing the newest 2; use --limit to see more)"
    )


async def test_resolve_explains_what_it_cannot_do(
    tmp_path: Path, cli: CliRunner
) -> None:
    url = f"sqlite:///{tmp_path / 'l.db'}"
    async with opened(url) as store:
        done, lost = await committed_and_unknown(store)
        await store.acquire_leases(lost, (), "worker-1", 30.0)

    async def refused(*argv: str) -> str:
        result = await cli("resolve", *argv, "--store", url)
        assert (result.code, result.out) == (1, "")
        return result.err

    assert await refused("act_missing", "--committed", "--by", "jay") == (
        "oncer: no action act_missing in this ledger\n"
    )
    assert "is COMMITTED, not UNKNOWN" in await refused(done, "--failed", "--by", "jay")
    assert "being run by a worker" in await refused(lost, "--committed", "--by", "jay")
    assert "by must name" in await refused(lost, "--committed", "--by", "  ")


@pytest.mark.parametrize(
    "argv",
    [
        ["resolve", "act_1", "--by", "jay"],  # neither --committed nor --failed
        ["resolve", "act_1", "--committed", "--failed", "--by", "jay"],
        ["resolve", "act_1", "--committed"],  # no --by
        ["list", "--limit", "0"],
        ["list", "--status", "DONE"],
        [],
    ],
)
async def test_bad_usage_exits_2(cli: CliRunner, argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        await cli(*argv)
    assert exit_info.value.code == 2


async def test_recover_moves_stuck_actions_once(store_url: str, cli: CliRunner) -> None:
    async with opened(store_url) as store:
        done, _ = await committed_and_unknown(store)
        stuck = await stuck_action(store)

    first = await cli("recover", "--store", store_url)
    assert first.out.splitlines()[:2] == [
        "Moved 1 stuck action to UNKNOWN:",
        f"  {stuck}",
    ]
    second = await cli("recover", "--store", store_url)
    assert second.out.startswith("Nothing stuck")


async def stuck_action(store: LedgerStore) -> str:
    """An action left IN_FLIGHT by a worker whose lease has expired."""
    from oncer.core.ledger import apply_trigger, record_intent
    from oncer.core.models import ActionPatch, Mode
    from oncer.core.status import Status, Trigger

    row = await record_intent(
        store,
        action_type="crm.create_contact",
        connector="crm",
        keys={"email": "stuck@example.com"},
        payload={},
        mode=Mode.ENFORCE,
        sensitive_fields=(),
    )
    await store.acquire_leases(row.action_id, (), "dead-worker", 0.05)
    await apply_trigger(
        store,
        row.action_id,
        Status.PENDING,
        Trigger.EXECUTE_STARTED,
        ActionPatch(increment_attempts=True),
        owner="dead-worker",
    )
    await asyncio.sleep(0.1)
    return row.action_id


async def test_reading_never_creates_or_changes_a_ledger(
    tmp_path: Path, cli: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    where = await asyncio.to_thread(tmp_path.resolve)
    missing = await cli("list")
    assert missing.code == 1
    assert missing.err == (
        f"oncer: no ledger at {where / 'oncer.db'}; pass --store or set"
        " ONCER_STORE to the ledger your agent uses\n"
    )
    assert not (tmp_path / "oncer.db").exists()

    url = f"sqlite:///{tmp_path / 'l.db'}"
    async with opened(url) as store:
        stuck = await stuck_action(store)
    monkeypatch.setenv("ONCER_STORE", url)
    listed = await cli("list")  # no sweep: still IN_FLIGHT
    assert stuck in listed.out and "IN_FLIGHT" in listed.out


async def test_bad_store_and_since_values_are_one_line_errors(
    tmp_path: Path, cli: CliRunner
) -> None:
    bad_url = await cli("list", "--store", "mysql://jay:hunter2@db/x")
    assert bad_url.code == 1
    assert "unsupported store URL" in bad_url.err and "hunter2" not in bad_url.err

    url = f"sqlite:///{tmp_path / 'l.db'}"
    async with opened(url):
        pass
    bad_since = await cli("list", "--store", url, "--since", "yesterday")
    assert bad_since.err.startswith("oncer: can't read --since 'yesterday'")


async def test_no_command_prints_a_secret(tmp_path: Path, cli: CliRunner) -> None:
    url = f"sqlite:///{tmp_path / 'l.db'}"
    async with opened(url) as store:
        _, lost = await committed_and_unknown(store)
    note = f"the token was {SECRETS[2]}"
    await cli(
        "resolve", lost, "--committed", "--by", "jay", "--note", note, "--store", url
    )

    outputs = [
        (await cli(*argv, "--store", url)).out
        for argv in (
            ["list"],
            ["list", "--json"],
            ["timeline", lost],
            ["timeline", lost, "--json"],
        )
    ]
    for output in outputs:
        assert PHONE not in output
        assert SECRETS[2] not in output
    assert "[REDACTED]" in outputs[2]  # the error message and the note


async def test_a_plain_file_path_is_a_store(tmp_path: Path, cli: CliRunner) -> None:
    async with opened(f"sqlite:///{tmp_path / 'l.db'}"):
        pass
    listed = await cli("list", "--store", str(tmp_path / "l.db"))
    assert (listed.code, listed.err) == (0, "")


async def test_a_ledger_that_cannot_be_opened_is_one_line(
    tmp_path: Path, cli: CliRunner
) -> None:
    (tmp_path / "dir.db").mkdir()  # exists, but isn't a file SQLite can open
    for command in ("list", "recover"):
        result = await cli(command, "--store", str(tmp_path / "dir.db"))
        assert result.code == 1
        assert len(result.err.splitlines()) == 1, result.err
        assert result.err.startswith("oncer: ")
        assert "Traceback" not in result.err


async def test_unexpected_errors_are_one_line_and_debug_shows_the_traceback(
    tmp_path: Path, cli: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"sqlite:///{tmp_path / 'l.db'}"
    async with opened(url):
        pass

    async def broken(*args: object, **kwargs: object) -> None:
        raise KeyError("a stored value that must not be printed")

    monkeypatch.setattr(SqliteStore, "list", broken)
    plain = await cli("list", "--store", url)
    assert plain.code == 1
    assert plain.err == (
        "oncer: unexpected error (KeyError); run again with --debug for the details\n"
    )
    debug = await cli("--debug", "list", "--store", url)
    assert debug.code == 1
    assert "Traceback" in debug.err and "must not be printed" in debug.err
    assert (await cli("list", "--store", url, "--debug")).err.count("Traceback") == 1


async def test_shadow_actions_are_marked_in_list_and_resolve(
    store_url: str, cli: CliRunner
) -> None:
    async def save(contact: Contact) -> str:
        raise TimeoutError("no response")

    async with opened(store_url) as store:
        action = oncer.wrap(
            save,
            type="crm.create_contact",
            keys=lambda contact: {"email": contact.email},
            mode="shadow",
            store=store,
        )
        with pytest.raises(TimeoutError):
            await action(Contact(email="lost@example.com"))
        [row] = await store.list(ListFilter())

    listed = await cli("list", "--store", store_url)
    [line] = [line for line in listed.out.splitlines() if row.action_id in line]
    assert "shadow" in line.split()

    resolved = await cli(
        "resolve", row.action_id, "--failed", "--by", "jay", "--store", store_url
    )
    assert resolved.code == 0
    assert resolved.out.splitlines()[1] == (
        "This was a shadow-mode action: Oncer only observed it and blocked nothing."
        " Resolving it records what happened; it changes nothing in the other system."
    )


async def test_resolve_ref_is_shown_in_list_and_timeline(
    store_url: str, cli: CliRunner
) -> None:
    async with opened(store_url) as store:
        _, lost = await committed_and_unknown(store)

    resolved = await cli(
        "resolve",
        lost,
        "--committed",
        "--by",
        "jay",
        "--ref",
        "c_77",
        "--store",
        store_url,
    )
    assert resolved.out == f"{lost} is now COMMITTED (resolved by jay, record c_77).\n"
    listed = await cli("list", "--store", store_url)
    [line] = [line for line in listed.out.splitlines() if lost in line]
    assert "c_77" in line.split()
    timeline = await cli("timeline", lost, "--store", store_url)
    assert "External ref: c_77" in timeline.out
    assert "Resolved by jay as committed (record c_77)" in timeline.out


async def test_resolve_ref_needs_committed(store_url: str, cli: CliRunner) -> None:
    async with opened(store_url) as store:
        _, lost = await committed_and_unknown(store)
    refused = await cli(
        "resolve",
        lost,
        "--failed",
        "--by",
        "jay",
        "--ref",
        "c_77",
        "--store",
        store_url,
    )
    assert (refused.code, refused.err) == (
        1,
        "oncer: --ref goes with --committed: a failed write made no record\n",
    )
