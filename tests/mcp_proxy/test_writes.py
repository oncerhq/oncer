"""Write tools through the proxy: every branch of the executor, as the model sees it."""

import asyncio
import json
from pathlib import Path

import pytest
from mcp_proxy_support import (
    CREATE,
    GUARD,
    PROBE,
    ledger,
    oncer_line,
    proxied,
    status,
    texts,
)
from mcp_types import CallToolResult

from oncer.mcp_proxy.replies import _found, _text
from oncer.store.base import LedgerStore

__all__ = ["ledger"]  # the fixture


async def test_a_new_write_is_sent_once_and_reported_done(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, CREATE) as p:
        result = await p.create("ana@example.com")
    assert result.is_error is False
    assert result.structured_content == {
        "id": "r_1",
        "email": "ana@example.com",
        "name": "Ana",
    }
    assert texts(result)[0].startswith("{")  # the upstream's own content first
    action = status(result)["action_id"]
    assert oncer_line(result) == (
        f"{GUARD} this write happened (action {action}, record r_1)."
        " The action completed. You may confirm it to the user."
    )
    assert status(result) == {
        "action_id": action,
        "status": "COMMITTED",
        "external_ref": "r_1",
        "attempts": 1,
        "needs_human": False,
    }
    assert len(p.state.records()) == 1


async def test_a_model_style_repeat_is_not_sent_again(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, CREATE) as p:
        first = await p.create("ana@example.com")
        again = await p.create("ana@example.com")  # a new turn, a new tool_call_id
    action = status(first)["action_id"]
    assert status(again)["action_id"] == action
    assert status(again)["status"] == "COMMITTED"
    assert again.content[:-1] == []  # reference-only: the result wasn't kept
    line = oncer_line(again)
    assert line.startswith(
        f"{GUARD} this write was already done earlier, so it was not sent again"
        f" (action {action}, recorded "
    )
    assert line.endswith(
        "Z, record r_1). The action completed. You may confirm it to the user."
        " This reply is marked as an error only because the tool's original result"
        " can't be shown again; the write itself did happen."
    )
    # The tool declares an output schema; a client rejects a success without it.
    assert again.is_error is True
    assert len(p.state.calls("create_record")) == 1
    assert len(p.state.records()) == 1


async def test_a_repeat_without_external_ref_says_when_only(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    write = {**CREATE, "external_ref": None}
    async with proxied(tmp_path, ledger, write) as p:
        await p.create("ana@example.com")
        again = await p.create("ana@example.com")
    assert status(again)["external_ref"] is None
    assert ", record " not in oncer_line(again)


async def test_store_result_returns_the_kept_result_redacted(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    write = {**CREATE, "store_result": True, "sensitive_fields": ["name"]}
    async with proxied(tmp_path, ledger, write) as p:
        await p.create("ana@example.com", name="Ana Souza")
        again = await p.create("ana@example.com", name="Ana Souza")
    assert again.structured_content == {
        "id": "r_1",
        "email": "ana@example.com",
        "name": "[REDACTED]",
        "oncer": oncer_line(again),  # for clients that show only structured content
    }
    assert "Ana Souza" not in str(again.model_dump())
    assert oncer_line(again).startswith(f"{GUARD} this write was already done earlier")


async def test_same_key_with_other_arguments_is_refused_not_sent(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, CREATE) as p:
        await p.create("ana@example.com", name="Ana")
        other = await p.create("ana@example.com", name="Ana Souza")
    assert other.is_error is True
    assert oncer_line(other).startswith(f"{GUARD} not sent. ")
    assert "A write with the same email was already recorded with different" in (
        oncer_line(other)
    )
    assert len(p.state.calls("create_record")) == 1


async def test_an_upstream_error_result_is_failed_and_passed_through(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, CREATE) as p:
        p.state.queue("create_record", "error_before_write")
        failed = await p.create("ana@example.com", name="")
        fixed = await p.create(
            "ana@example.com", name="Ana"
        )  # a FAILED write may change
    assert failed.is_error is True
    assert texts(failed)[0] == (
        "Reply from fake-crm (not from Oncer): Error executing tool create_record:"
        " name is not valid: must not be empty"
    )
    action = status(failed)["action_id"]
    assert oncer_line(failed) == (
        f"{GUARD} this write did not happen (action {action})."
        " The action did not happen. You may retry or tell the user it failed."
    )
    assert status(failed)["status"] == "FAILED"
    assert status(fixed)["status"] == "COMMITTED"
    assert status(fixed)["action_id"] == action
    assert len(p.state.records()) == 1


async def test_a_lost_response_is_found_by_the_probe_and_not_resent(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, {**CREATE, "probe": PROBE}) as p:
        p.state.queue("create_record", "drop_after_write")
        first = await p.create("ana@example.com")
        again = await p.create("ana@example.com")
    action = status(first)["action_id"]
    record = {"id": "r_1", "email": "ana@example.com", "name": "Ana"}
    # The record the probe found has the tool's result shape, so it stands in.
    assert first.is_error is False
    noted = {**record, "oncer": oncer_line(first)}
    assert first.structured_content == noted
    assert texts(first)[0] == json.dumps(noted, indent=2)
    assert oncer_line(first) == (
        f"{GUARD} this write happened: a check of the system found it, so it was not"
        f" sent again (action {action}, record r_1). The result shown is the"
        " record that check found, not the reply to the original call."
        " The action completed. You may confirm it to the user."
    )
    assert status(first)["status"] == "COMMITTED"
    assert oncer_line(again).startswith(f"{GUARD} this write was already done earlier")
    assert len(p.state.calls("create_record")) == 1
    assert len(p.state.records()) == 1


async def test_an_uncertain_error_result_is_unknown_then_probed(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, {**CREATE, "probe": PROBE}) as p:
        p.state.queue("create_record", "uncertain_error")
        result = await p.create("ana@example.com")
    assert status(result)["status"] == "COMMITTED"
    assert "a check of the system found it" in oncer_line(result)
    assert len(p.state.records()) == 1


async def test_probe_not_found_retries_once_and_commits(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, {**CREATE, "probe": PROBE}) as p:
        p.state.queue("create_record", "uncertain_no_write")
        result = await p.create("ana@example.com")
    assert status(result)["status"] == "COMMITTED"
    assert status(result)["attempts"] == 2
    assert oncer_line(result).startswith(f"{GUARD} this write happened (action ")
    assert len(p.state.calls("create_record")) == 2
    assert len(p.state.records()) == 1


async def test_a_record_that_shows_up_late_is_waited_for(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    write = {**CREATE, "probe": PROBE, "visibility_delay": 0.6}
    async with proxied(tmp_path, ledger, write) as p:
        p.state.set_visibility_delay(0.4)
        p.state.queue("create_record", "drop_after_write")
        result = await p.create("ana@example.com")
    assert status(result)["status"] == "COMMITTED"
    assert len(p.state.records()) == 1


async def test_a_lost_response_without_a_probe_needs_a_person(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, CREATE) as p:
        p.state.queue("create_record", "drop_after_write")
        first = await p.create("ana@example.com")
        again = await p.create("ana@example.com")
    action = status(first)["action_id"]
    assert first.is_error is True
    assert first.content[:-1] == []
    line = oncer_line(first)
    assert line == (
        f"{GUARD} it is not known whether this write happened (action {action})."
        " Do not call this tool again. The result could not be confirmed"
        " automatically and needs a person to check it. Tell the user it is"
        " unconfirmed. A person can check the system and settle it with: oncer"
        f" resolve {action} --committed (or --failed) --by NAME"
    )
    assert "try again" not in line.lower()
    assert status(first) == {
        "action_id": action,
        "status": "UNKNOWN",
        "external_ref": None,
        "attempts": 1,
        "needs_human": True,
    }
    assert status(again)["status"] == "UNKNOWN"
    assert "try again" not in oncer_line(again).lower()
    assert len(p.state.calls("create_record")) == 1  # never sent a second time


async def test_an_ambiguous_probe_needs_a_person(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, {**CREATE, "probe": PROBE}) as p:
        p.state.write("ana@example.com", "Ana", None)
        p.state.write("ana@example.com", "Ana", None)
        result = await p.create("ana@example.com")
    # The guard probe sees two records before sending: nothing is sent at all.
    assert status(result)["needs_human"] is True
    assert texts(result) == [oncer_line(result)]
    assert "oncer resolve" in oncer_line(result)
    assert p.state.calls("create_record") == []


async def test_a_failing_probe_leaves_it_unknown(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, {**CREATE, "probe": PROBE}) as p:
        p.state.queue("create_record", "drop_after_write")
        p.state.queue("search_records", "error_before_write")
        result = await p.create("ana@example.com")
    assert (status(result)["status"], status(result)["needs_human"]) == (
        "UNKNOWN",
        False,
    )
    assert oncer_line(result).endswith(
        "Do not call this tool again. Tell the user the result is being verified."
    )


async def test_a_concurrent_identical_call_is_told_it_is_in_progress(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    write = {**CREATE, "timeout": 5.0, "lease_wait": 0.0}
    async with proxied(tmp_path, ledger, write) as p:
        p.state.queue("create_record", "delay:0.5")
        first, second = await asyncio.gather(
            p.create("ana@example.com"), p.create("ana@example.com")
        )
    busy = first if first.is_error else second
    done = second if busy is first else first
    assert status(done)["status"] == "COMMITTED"
    assert status(busy)["status"] == "UNKNOWN"
    assert oncer_line(busy) == (
        f"{GUARD} another call is making this same write right now, so it was not"
        f" sent again (action {status(busy)['action_id']}). Another worker is"
        " processing this. Do not retry. Tell the user it is in progress."
    )
    assert len(p.state.calls("create_record")) == 1


async def test_a_missing_key_argument_is_refused_without_sending(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    write = {**CREATE, "key": ["email", "account.id"]}
    async with proxied(tmp_path, ledger, write) as p:
        result = await p.create("ana@example.com")
    assert result.is_error is True
    assert oncer_line(result) == (
        f"{GUARD} not sent. This write is identified by email and account.id, and"
        " account.id is missing, so nothing was sent and nothing was written. Call"
        " it again with account.id."
    )
    assert p.state.calls("create_record") == []


async def test_the_action_id_can_be_passed_to_the_upstream(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    write = {**CREATE, "inject_key": {"argument": "idempotency_key", "meta": True}}
    async with proxied(tmp_path, ledger, write) as p:
        result = await p.create("ana@example.com")
    action = status(result)["action_id"]
    [call] = p.state.calls("create_record")
    assert call["arguments"] == {
        "email": "ana@example.com",
        "name": "Ana",
        "idempotency_key": action,
    }
    meta = call["meta"]
    assert isinstance(meta, dict) and meta["io.oncer/action_id"] == action


async def test_a_broken_external_ref_path_still_commits(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, {**CREATE, "external_ref": "nope"}) as p:
        result = await p.create("ana@example.com")
    assert (status(result)["status"], status(result)["external_ref"]) == (
        "COMMITTED",
        None,
    )


async def test_sensitive_arguments_never_reach_the_ledger(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    write = {
        **CREATE,
        "sensitive_fields": ["name"],
        "store_payload": True,
        "store_result": True,
    }
    async with proxied(tmp_path, ledger, write) as p:
        p.state.queue("create_record", "error_before_write")
        failed = await p.create("ana@example.com", name="Ana Secreta")
        done = await p.create("ana@example.com", name="Ana Secreta")
    assert "Ana Secreta" not in str(failed.model_dump())  # the error echoes nothing
    action = status(done)["action_id"]
    assert isinstance(action, str)
    row = await ledger.get(action)
    stored = str(row.model_dump()) + str(await ledger.events(action))
    assert "ana@example.com" in stored  # the key is kept...
    assert "Ana Secreta" not in stored  # ...the sensitive argument is not


NOTE = {"tool": "add_note", "key": ["email", "text"], "timeout": 0.3}


async def test_a_repeat_of_a_tool_without_output_schema_is_a_plain_success(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, NOTE) as p:
        arguments = {"email": "ana@example.com", "text": "call back"}
        first = await p.client.call_tool("add_note", arguments)
        again = await p.client.call_tool("add_note", arguments)
    assert texts(first)[0] == "Added a note for ana@example.com."
    assert (first.is_error, again.is_error) == (False, False)
    assert oncer_line(again).startswith(f"{GUARD} this write was already done earlier")
    assert "marked as an error" not in oncer_line(again)
    assert len(p.state.calls("add_note")) == 1


async def test_a_kept_result_that_still_fits_the_schema_is_a_success(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    write = {**CREATE, "store_result": True, "sensitive_fields": ["id"]}
    async with proxied(tmp_path, ledger, write) as p:
        await p.create("ana@example.com")
        again = await p.create("ana@example.com")
    # "id" is a string in the schema, so "[REDACTED]" still fits it.
    assert again.is_error is False
    assert again.structured_content == {
        "id": "[REDACTED]",
        "email": "ana@example.com",
        "name": "Ana",
        "oncer": oncer_line(again),
    }


async def test_free_text_is_never_kept(tmp_path: Path, ledger: LedgerStore) -> None:
    write = {**NOTE, "store_result": True}
    async with proxied(tmp_path, ledger, write) as p:
        arguments = {"email": "ana@example.com", "text": "call back"}
        await p.client.call_tool("add_note", arguments)
        again = await p.client.call_tool("add_note", arguments)
    assert texts(again) == [oncer_line(again)]
    row = await ledger.get(str(status(again)["action_id"]))
    assert "Added a note" not in str(row.evidence)


def test_a_found_record_stands_in_only_if_it_fits_the_schema() -> None:
    schema: dict[str, object] = {
        "type": "object",
        "properties": {"id": {"type": "integer"}},
        "required": ["id"],
    }
    assert _found({"id": 7}, schema) == ([_text('{\n  "id": 7\n}')], {"id": 7})
    assert _found({"id": "seven"}, schema) == ([], None)
    assert _found([{"id": 7}], schema) == ([], None)
    assert _found({"id": 7}, None) == ([], None)


ERROR_FLAGGED = (
    " This reply is marked as an error only because the tool's original result"
    " can't be shown again; the write itself did happen."
)


async def test_a_repeat_shows_the_record_the_probe_finds_now(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, {**CREATE, "probe": PROBE}) as p:
        first = await p.create("ana@example.com")
        searches = len(p.state.calls("search_records"))
        again = await p.create("ana@example.com")
    action = status(first)["action_id"]
    record = {"id": "r_1", "email": "ana@example.com", "name": "Ana"}
    assert again.is_error is False
    noted = {**record, "oncer": oncer_line(again)}
    assert again.structured_content == noted
    assert texts(again)[0] == json.dumps(noted, indent=2)
    line = oncer_line(again)
    assert line.startswith(
        f"{GUARD} this write was already done earlier, so it was not sent again"
        f" (action {action}, recorded "
    )
    assert line.endswith(
        "Z, record r_1). The result shown is the record a check of the system found"
        " now, not the reply to the original call. The action completed. You may"
        " confirm it to the user."
    )
    assert len(p.state.calls("search_records")) == searches + 1  # one lookup
    assert len(p.state.calls("create_record")) == 1
    row = await ledger.get(str(action))
    assert "Ana" not in str(row.evidence)  # shown, never stored


@pytest.mark.parametrize(
    ("case", "probe"),
    [
        ("finds nothing", PROBE),
        ("errors", PROBE),
        ("record doesn't fit the schema", {**PROBE, "tool": "search_record_ids"}),
    ],
)
async def test_a_repeat_stays_error_flagged_when_the_lookup_cannot_help(
    tmp_path: Path, ledger: LedgerStore, case: str, probe: dict[str, object]
) -> None:
    async with proxied(tmp_path, ledger, {**CREATE, "probe": probe}) as p:
        await p.create("ana@example.com")
        if case == "finds nothing":
            p.state.set_visibility_delay(3600)
        elif case == "errors":
            p.state.queue("search_records", "error_before_write")
        again = await p.create("ana@example.com")
    assert again.is_error is True
    assert again.structured_content is None
    assert texts(again) == [oncer_line(again)]
    assert oncer_line(again).startswith(f"{GUARD} this write was already done earlier")
    assert oncer_line(again).endswith(
        " The action completed. You may confirm it to the user." + ERROR_FLAGGED
    )
    assert status(again)["status"] == "COMMITTED"
    assert len(p.state.calls("create_record")) == 1


async def test_every_oncer_message_names_the_guard_and_the_upstream_is_labelled(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, CREATE) as p:
        new = await p.create("ana@example.com")
        repeat = await p.create("ana@example.com")
        p.state.queue("create_record", "error_before_write")
        failed = await p.create("bia@example.com", name="")
        refused = await p.client.call_tool("create_record", {"name": "No email"})
        p.state.queue("create_record", "drop_after_write")
        unknown = await p.create("caio@example.com")
    for reply in (new, repeat, failed, refused, unknown):
        assert isinstance(reply, CallToolResult)
        assert oncer_line(reply).startswith(GUARD + " ")
    upstream_said = texts(failed)[:-1]
    assert upstream_said and all(
        text.startswith("Reply from fake-crm (not from Oncer): ")
        for text in upstream_said
    )


async def test_a_schema_with_no_room_for_the_note_gets_an_error_shown_as_text(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    strict = {**CREATE, "tool": "create_strict_record", "probe": PROBE}
    async with proxied(tmp_path, ledger, strict) as p:
        args = {"email": "ana@example.com", "name": "Ana"}
        await p.client.call_tool("create_strict_record", args)
        again = await p.client.call_tool("create_strict_record", args)
    assert isinstance(again, CallToolResult)
    # Error results reach the model as text in every client: record and note.
    assert again.is_error is True
    assert again.structured_content is None
    record = {"id": "r_1", "email": "ana@example.com", "name": "Ana"}
    assert texts(again)[0] == json.dumps(record, indent=2)
    assert oncer_line(again).startswith(f"{GUARD} this write was already done")
    assert oncer_line(again).endswith(
        " This reply is marked as an error only so that this note reaches you; the"
        " write itself did happen."
    )
    assert len(p.state.calls("create_strict_record")) == 1


async def test_replies_that_need_a_person_never_hide_their_note(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    # No structured content: every client then shows the text to the model.
    async with proxied(tmp_path, ledger, CREATE) as p:
        p.state.queue("create_record", "drop_after_write")
        unknown = await p.create("ana@example.com")
        again = await p.create("ana@example.com")
        p.state.queue("create_record", "error_before_write")
        failed = await p.create("bia@example.com")
        refused = await p.client.call_tool("create_record", {"name": "No email"})
    for reply in (unknown, again, failed, refused):
        assert isinstance(reply, CallToolResult)
        assert reply.is_error is True
        assert reply.structured_content is None
        assert oncer_line(reply).startswith(GUARD)
    assert "oncer resolve" in oncer_line(unknown)
