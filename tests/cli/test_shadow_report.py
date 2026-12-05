"""`oncer shadow-report`: counts, --probe, --apply, and what it says when idle."""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
import shadow_actions as app
from cli_support import CliRunner, opened
from shadow_actions import Contact

import oncer
from oncer import config
from oncer.cli import shadow_report
from oncer.core.ledger import record_intent
from oncer.core.models import (
    EventType,
    ListFilter,
    Mode,
    NewEvent,
    NewShadowIssue,
    ShadowIssueType,
)
from oncer.core.redact import redact
from oncer.store.base import LedgerStore

PROBE = ("--probe", "--import", "shadow_actions")
PHONE = "+55 11 99999-0000"


@pytest.fixture(autouse=True)
def clean_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("ONCER_STORE", raising=False)
    monkeypatch.delenv("ONCER_MODE", raising=False)
    app.reset()
    yield
    oncer.configure()
    app.reset()


async def a_week_of_shadow_mode(url: str) -> dict[str, str]:
    """Calls that show every outcome; returns action IDs by name."""
    oncer.configure(store=url)
    ids: dict[str, str] = {}

    async def call(name: str, action: oncer.Action[str], contact: Contact) -> None:
        try:
            await action(contact)
        except TimeoutError:
            pass
        ids[name] = await _id_of(url, action, contact)

    for i in range(3):  # the agent repeats a call that already succeeded
        contact = Contact(email=f"repeat{i}@example.com")
        await call(f"repeat{i}", app.create_contact, contact)
        await call(f"repeat{i}", app.create_contact, contact)
    app.DROP.update({"once@example.com", "twice@example.com"})
    app.LOSE.add("never@example.com")
    await call("once", app.create_contact, Contact(email="once@example.com"))
    await call("twice", app.create_contact, Contact(email="twice@example.com"))
    await call("twice", app.create_contact, Contact(email="twice@example.com"))
    await call("never", app.create_contact, Contact(email="never@example.com"))
    # A sensitive field is stored redacted, so only a positive probe counts.
    app.DROP.add("found@example.com")
    app.LOSE.add("lost@example.com")
    await call(
        "phone_found", app.with_phone, Contact(email="found@example.com", phone=PHONE)
    )
    await call(
        "phone_lost", app.with_phone, Contact(email="lost@example.com", phone=PHONE)
    )
    app.DROP.update({"np@example.com", "nd@example.com", "flaky@example.com"})
    await call("no_probe", app.no_probe, Contact(email="np@example.com"))
    await call("no_payload", app.no_payload, Contact(email="nd@example.com"))
    await call("flaky", app.flaky_probe, Contact(email="flaky@example.com"))
    await config.close_current_store()
    return ids


async def _id_of(url: str, action: oncer.Action[str], contact: Contact) -> str:
    async with opened(url) as store:
        rows = await store.list(
            ListFilter(action_type=action.spec.action_type, limit=10_000)
        )
    keys = {"email": contact.email}
    return next(row.action_id for row in rows if row.business_keys == keys)


async def report(cli: CliRunner, url: str, *argv: str) -> dict[str, object]:
    result = await cli("shadow-report", "--store", url, "--json", *argv)
    assert result.code == 0, result.err
    parsed: dict[str, object] = json.loads(result.out)
    return parsed


async def test_counts_without_probing(store_url: str, cli: CliRunner) -> None:
    await a_week_of_shadow_mode(store_url)
    numbers = await report(cli, store_url)
    assert numbers["actions_recorded"] == 11
    assert numbers["calls"] == {"repeat_calls": 3, "races": 0, "uncertain_writes": 8}
    assert numbers["actions"] == {"repeat_calls": 3, "races": 0, "uncertain_writes": 8}
    assert numbers["repeated_after_uncertain"] == 1
    assert numbers["probed"] is False
    assert numbers["checks"] is None

    text = (await cli("shadow-report", "--store", store_url)).out
    assert "Oncer recorded 11 new actions in shadow mode" in text
    assert "      3 repeat calls\n" in text
    assert "      8 uncertain writes\n" in text
    assert "The agent then called again once" in " ".join(text.split())
    assert "oncer shadow-report --probe --import yourapp.tools" in text
    assert "store_payload=True" in text


async def test_probe_checks_what_actually_happened(
    store_url: str, cli: CliRunner
) -> None:
    ids = await a_week_of_shadow_mode(store_url)
    numbers = await report(cli, store_url, *PROBE)

    assert numbers["checks"] == {
        "repeat_calls": {
            "actions": 3,
            "duplicated": 3,
            "one_record": 0,
            "no_record": 0,
            "not_checked": 0,
        },
        "races": {
            "actions": 0,
            "duplicated": 0,
            "one_record": 0,
            "no_record": 0,
            "not_checked": 0,
        },
        "uncertain_writes": {
            "actions": 8,
            "duplicated": 1,  # twice: lost response, then the agent called again
            "one_record": 2,  # once, phone_found
            "no_record": 1,  # never
            "not_checked": 4,  # phone_lost, no_probe, no_payload, flaky
        },
    }
    assert numbers["repeat_calls_now_duplicated"] == 3
    assert numbers["not_checked"] == {
        "no_probe": 1,
        "payload_not_stored": 1,
        "payload_redacted": 1,
        "probe_error": 1,
    }
    examples = numbers["examples"]
    assert isinstance(examples, dict)
    assert ids["twice"] == examples["uncertain_writes"][0]  # duplicated ones first

    # Probing records evidence and changes no status.
    async with opened(store_url) as store:
        assert (await store.get(ids["once"])).status.value == "UNKNOWN"
        probe_runs = [
            e for e in await store.events(ids["once"]) if e.type is EventType.PROBE_RUN
        ]
        assert [e.data for e in probe_runs] == [
            {
                "kind": "found",
                "external_ref": "c_once@example.com",
                "evidence": None,
                "source": "shadow-report",
            }
        ]
        flaky = await store.events(ids["flaky"])
        assert flaky[-1].data == {
            "error_type": "ConnectionError",
            "message": "ConnectionError: search service down",
            "source": "shadow-report",
        }

    text = (await cli("shadow-report", "--store", store_url, *PROBE)).out
    assert "Of the 3 repeat calls, 3 were for actions that now have duplicate" in text
    assert "Not checked: 4 actions, and why:" in text
    assert "1: the payload wasn't stored. Fix: set store_payload=True" in text
    assert "1: the action has no probe. Fix: add probe=" in text
    assert "1: the probe found nothing, but the stored payload has redacted" in text
    assert "1: the probe raised an error or timed out" in text
    table = text[text.index("Checked against") :].splitlines()[1:4]
    assert table[1].split() == ["repeat", "calls", "3", "3", "0", "0", "0"]
    assert table[2].split() == ["uncertain", "writes", "8", "1", "2", "1", "4"]


async def test_apply_moves_unknowns_like_enforce_mode_and_numbers_stay_put(
    store_url: str, cli: CliRunner
) -> None:
    ids = await a_week_of_shadow_mode(store_url)
    before = await report(cli, store_url, *PROBE)

    applied = await report(cli, store_url, *PROBE, "--apply")
    assert applied["applied"] == {
        "committed": 1,  # once
        "failed": 1,  # never
        # twice (ambiguous), no_probe, and phone_found and phone_lost: their probes
        # ran on a redacted payload, so --apply never trusts them.
        "needs_human": 4,
        "busy": 0,
    }
    again = await report(cli, store_url, *PROBE, "--apply")
    assert again["applied"] == {
        "committed": 0,
        "failed": 0,
        "needs_human": 4,
        "busy": 0,
    }
    after = await report(cli, store_url, *PROBE)
    # Applying records the refs the probes found; the counts never move.
    moving = ("applied", "since", "until", "example_refs")
    for numbers in (applied, again, after):
        assert {k: v for k, v in numbers.items() if k not in moving} == {
            k: v for k, v in before.items() if k not in moving
        }
    assert ids["once"] in after["example_refs"]  # type: ignore[operator]

    async with opened(store_url) as store:
        statuses = {
            name: (await store.get(ids[name])).status.value
            for name in (
                "once",
                "never",
                "twice",
                "no_probe",
                "flaky",
                "repeat0",
                "phone_found",
                "phone_lost",
            )
        }
        assert statuses == {
            "phone_found": "UNKNOWN",
            "phone_lost": "UNKNOWN",
            "once": "COMMITTED",
            "never": "FAILED",
            "twice": "UNKNOWN",
            "no_probe": "UNKNOWN",
            "flaky": "UNKNOWN",
            "repeat0": "COMMITTED",
        }
        assert (await store.get(ids["once"])).resolved_by == "probe"
        flags = [
            e
            for e in await store.events(ids["twice"])
            if e.type is EventType.NEEDS_HUMAN
        ]
        assert len(flags) == 1  # applying twice doesn't flag twice

    text = (await cli("list", "--store", store_url, "--status", "UNKNOWN")).out
    assert text.count("UNKNOWN (needs a person)") == 4
    applied_text = (
        await cli("shadow-report", "--store", store_url, *PROBE, "--apply")
    ).out
    assert (
        "--apply: moved 0 UNKNOWN actions to COMMITTED and 0 to FAILED; 4 actions"
        " need a person (oncer list --status UNKNOWN)." in applied_text
    )


async def test_apply_flags_a_match_found_with_a_redacted_payload(
    tmp_path: Path, cli: CliRunner
) -> None:
    url = f"sqlite:///{tmp_path / 'l.db'}"
    oncer.configure(store=url)
    app.DROP.add("ana@example.com")
    with pytest.raises(TimeoutError):  # saved, but the response was lost
        await app.with_phone(Contact(email="ana@example.com", phone=PHONE))
    await config.close_current_store()
    async with opened(url) as store:
        [row] = await store.list(ListFilter(action_type="test.shadow.with_phone"))
        assert row.payload == {
            "contact": {"email": "ana@example.com", "phone": "[REDACTED]"}
        }

    looked = await report(cli, url, *PROBE)
    checks = looked["checks"]
    assert isinstance(checks, dict)
    assert checks["uncertain_writes"]["one_record"] == 1  # the report counts it

    applied = await report(cli, url, *PROBE, "--apply")
    assert applied["applied"] == {
        "committed": 0,
        "failed": 0,
        "needs_human": 1,
        "busy": 0,
    }
    async with opened(url) as store:
        after = await store.get(row.action_id)
        assert (after.status.value, after.resolved_by) == ("UNKNOWN", None)
        events = await store.events(row.action_id)
    probe = [e.data for e in events if e.type is EventType.PROBE_RUN]
    assert (
        probe
        == [
            {
                "kind": "found",
                "external_ref": "c_ana@example.com",
                "evidence": None,
                "source": "shadow-report",
            }
        ]
        * 2
    )
    [flag] = [e for e in events if e.type is EventType.NEEDS_HUMAN]
    assert flag.data == {
        "reason": "probe ran on a redacted payload, so the match can't be trusted",
        "source": "shadow-report",
    }
    timeline = (await cli("timeline", row.action_id, "--store", url)).out
    assert "Status:       UNKNOWN (needs a person)" in timeline
    assert PHONE not in timeline


async def seed(
    store: LedgerStore,
    action_type: str,
    findings: list[str],
    payload: object = None,
) -> str:
    row = await record_intent(
        store,
        action_type=action_type,
        connector="test",
        keys={"n": len(findings), "t": action_type, "p": str(payload)},
        payload=payload,
        mode=Mode.SHADOW,
        sensitive_fields=(),
        store_payload=payload is not None,
    )
    for finding in findings:
        await store.append_event(
            NewEvent(
                action_id=row.action_id,
                type=EventType.SHADOW_FINDING,
                data=redact({"finding": finding}, ()),
            )
        )
    return row.action_id


async def test_races_and_everything_else_it_mentions(
    tmp_path: Path, cli: CliRunner
) -> None:
    url = f"sqlite:///{tmp_path / 'l.db'}"
    async with opened(url) as store:
        await seed(store, "test.shadow.elsewhere", ["would_report_in_progress"] * 2)
        await seed(
            store,
            "test.shadow.create_contact",
            ["would_mark_unknown"],
            payload={"contact": {"no_email": True}},
        )
        await seed(
            store,
            "test.shadow.other",
            [
                "would_wait_for_lease",
                "would_raise_payload_conflict",
                "guard_probe_failed",
            ],
        )
        await store.record_shadow_issue(
            NewShadowIssue(
                action_type="test.shadow.bad_keys",
                connector="test",
                issue=ShadowIssueType.INVALID_BUSINESS_KEYS,
                error_type="KeyError",
            )
        )

    numbers = await report(cli, url, *PROBE)
    assert numbers["calls"] == {"repeat_calls": 0, "races": 2, "uncertain_writes": 1}
    assert numbers["not_checked"] == {"not_imported": 1, "payload_mismatch": 1}
    text = (await cli("shadow-report", "--store", url, *PROBE)).out
    assert "      2 races (on 1 action)\n" in text
    assert "nothing declares the action. Fix: pass the module" in text
    assert "no longer fits the function's arguments" in text
    assert "1 calls would have waited for a busy shared resource" in text
    assert "1 calls reused an action's business keys with a different payload" in text
    assert "1 checks before acting raised an error" in text
    assert "1 calls to test.shadow.bad_keys had invalid business keys" in text


async def test_two_actions_with_one_type_are_not_guessed_between(
    tmp_path: Path, cli: CliRunner
) -> None:
    url = f"sqlite:///{tmp_path / 'l.db'}"
    async with opened(url) as store:
        await seed(
            store,
            "test.shadow.create_contact",
            ["would_mark_unknown"],
            payload={"contact": {"email": "a@example.com", "phone": ""}},
        )
    twin = oncer.wrap(
        lambda contact: "x",
        type="test.shadow.create_contact",
        keys=lambda contact: {"email": contact.email},
        probe=app.find_contact,
    )
    numbers = await report(cli, url, *PROBE)
    assert numbers["not_checked"] == {"declared_twice": 1}
    del twin


async def test_says_plainly_when_there_is_nothing_to_report(
    tmp_path: Path, cli: CliRunner
) -> None:
    url = f"sqlite:///{tmp_path / 'l.db'}"
    async with opened(url) as store:
        await oncer.wrap(
            lambda: "x", type="t.enforced", keys=lambda: {"a": 1}, store=store
        ).run()
    idle = (await cli("shadow-report", "--store", url)).out
    assert "No shadow-mode activity in the last 7 days." in idle
    assert 'mode="shadow"' in idle

    oncer.configure(store=url)
    await app.create_contact(Contact(email="fine@example.com"))
    await config.close_current_store()
    quiet = (await cli("shadow-report", "--store", url)).out
    assert "Oncer recorded 1 new actions in shadow mode" in quiet
    assert "None of them would have been stopped" in quiet
    old = (await cli("shadow-report", "--store", url, "--since", "2999-01-01")).out
    assert "No shadow-mode activity since 2999-01-01 00:00:00Z" in old


async def test_says_when_it_read_only_part_of_the_period(
    tmp_path: Path, cli: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    await a_week_of_shadow_mode(f"sqlite:///{tmp_path / 'l.db'}")
    monkeypatch.setattr(shadow_report, "EVENT_LIMIT", 3)
    text = (await cli("shadow-report", "--store", f"sqlite:///{tmp_path / 'l.db'}")).out
    assert "Note: only the first 3 events were read" in text


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--apply"], "--apply needs --probe"),
        (["--probe"], "--probe needs --import MODULE"),
        (["--probe", "--import", "no_such_module"], "couldn't import no_such_module"),
        (["--since", "soon"], "can't read --since 'soon'"),
    ],
)
async def test_report_usage_errors(
    tmp_path: Path, cli: CliRunner, argv: list[str], message: str
) -> None:
    url = f"sqlite:///{tmp_path / 'l.db'}"
    async with opened(url):
        pass
    result = await cli("shadow-report", "--store", url, *argv)
    assert result.code == 1
    assert message in result.err
