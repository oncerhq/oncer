"""What the model sees after a write: the upstream's reply plus one plain sentence
that says whether the write happened, didn't, or is unknown."""

import json
from collections.abc import Sequence
from typing import TYPE_CHECKING

import jsonschema
from mcp import Client
from mcp_types import CallToolResult, ContentBlock, TextContent
from pydantic import JsonValue

from oncer.cli.durations import format_time
from oncer.core.models import ActionRow
from oncer.core.results import AgentMessages, OncerResult
from oncer.core.status import Status
from oncer.mcp_proxy.upstream import NotAToolResultError

if TYPE_CHECKING:
    from oncer.mcp_proxy.writes import CallExtras

RESULT_META = "io.oncer/result"
NOTE = "oncer"
"""The key that carries Oncer's sentence inside a result's structured content."""
KEPT = "kept_result"


def kept_result(result: CallToolResult) -> dict[str, object]:
    """What `store_result` keeps, for the executor to redact and store.

    Only data redaction can see into: structured content, and text blocks that
    are JSON, kept as data. Free text and other blocks are never kept: a
    sensitive value inside a sentence can't be found reliably.
    """
    texts: list[object] = []
    for block in result.content:
        if isinstance(block, TextContent):
            try:
                texts.append(json.loads(block.text))
            except json.JSONDecodeError:
                continue
    return {KEPT: {"structured": result.structured_content, "texts": texts}}


def guard(server: str) -> str:
    """How every Oncer-authored message starts: who is speaking, for whom."""
    return f"Oncer (the write guard between you and {server}):"


def server_name(upstream: Client) -> str:
    """The upstream's name as the model knows it, for labelling messages."""
    info = upstream.server_info
    if info is None:
        return "the upstream server"
    return info.title or info.name


def write_reply(
    outcome: OncerResult[CallToolResult],
    row: ActionRow,
    extras: "CallExtras",
    messages: AgentMessages,
    output_schema: dict[str, object] | None = None,
    *,
    server: str,
) -> CallToolResult:
    """The reply for a write that went through the ledger."""
    if outcome.status is Status.COMMITTED:
        return _committed(outcome, row, extras, output_schema, server)
    who = guard(server)
    shown = _error_content(extras, server)
    action = f"(action {outcome.action_id})"
    if outcome.status is Status.FAILED:
        why = "" if extras.error is None else _definitive_reason(extras.error)
        line = f"{who} this write did not happen {action}.{why}"
    elif outcome.agent_message == messages.in_progress:
        shown = []
        line = (
            f"{who} another call is making this same write right now, so it was"
            f" not sent again {action}."
        )
    else:
        line = f"{who} it is not known whether this write happened {action}."
    text = f"{line} {outcome.agent_message}"
    if outcome.needs_human:
        text += (
            " A person can check the system and settle it with: oncer resolve"
            f" {outcome.action_id} --committed (or --failed) --by NAME"
        )
    return _reply(outcome, [*shown, _text(text)], is_error=True)


def repeat_needs_record(
    outcome: OncerResult[CallToolResult],
    row: ActionRow,
    extras: "CallExtras",
    output_schema: dict[str, object] | None,
) -> bool:
    """A repeat whose reply has nothing schema-valid to show without a lookup."""
    is_repeat = (
        outcome.status is Status.COMMITTED
        and outcome.value is None
        and not extras.attempts
        and not extras.probes
    )
    return (
        is_repeat
        and output_schema is not None
        and not _fits(_kept(row)[1], output_schema)
    )


def not_sent_missing_key(
    key: Sequence[str], missing: str, *, server: str
) -> CallToolResult:
    """Enforce mode: an argument that identifies the write is missing."""
    who = guard(server)
    return _refusal(
        f"{who} not sent. This write is identified by {_names(key)}, and {missing}"
        " is missing, so nothing was sent and nothing was written. Call it again"
        f" with {missing}."
    )


def not_sent_bad_key(
    key: Sequence[str], error: Exception, *, server: str
) -> CallToolResult:
    """Enforce mode: an identifying argument can't form an action ID."""
    who = guard(server)
    return _refusal(
        f"{who} not sent. This write is identified by {_names(key)}, and they"
        f" can't identify it ({error}), so nothing was sent and nothing was written."
    )


def not_sent_conflict(
    key: Sequence[str], error: Exception, *, server: str
) -> CallToolResult:
    """Enforce mode: same identifying arguments, different other arguments."""
    who = guard(server)
    return _refusal(
        f"{who} not sent. {error}. A write with the same {_names(key)} was already"
        " recorded with different arguments, so nothing was sent. If this is a"
        f" different write, it needs a different {_names(key)}."
    )


def _committed(
    outcome: OncerResult[CallToolResult],
    row: ActionRow,
    extras: "CallExtras",
    output_schema: dict[str, object] | None,
    server: str,
) -> CallToolResult:
    who = guard(server)
    ref = "" if outcome.external_ref is None else f", record {outcome.external_ref}"
    action = f"action {outcome.action_id}"
    sent = outcome.value
    if sent is not None:
        line = f"{who} this write happened ({action}{ref})."
        content, structured = list(sent.content), sent.structured_content
    elif extras.attempts or extras.probes:
        line = (
            f"{who} this write happened: a check of the system found it, so it was"
            f" not sent again ({action}{ref})."
        )
        content, structured = _found(extras.found_record, output_schema)
        if structured is not None:
            line += (
                " The result shown is the record that check found, not the reply"
                " to the original call."
            )
    else:
        when = format_time(row.updated_at)
        line = (
            f"{who} this write was already done earlier, so it was not sent again"
            f" ({action}, recorded {when}{ref})."
        )
        content, structured = _kept(row)
        if not _fits(structured, output_schema):
            found = _found(extras.found_record, output_schema)
            if found[1] is not None:
                content, structured = found
                line += (
                    " The result shown is the record a check of the system found"
                    " now, not the reply to the original call."
                )
    text = f"{line} {outcome.agent_message}"
    if sent is not None:
        return _reply(
            outcome, [*content, _text(text)], is_error=False, structured=structured
        )
    if structured is None:
        if output_schema is None:
            return _reply(outcome, [_text(text)], is_error=False)
        # Clients reject a success without schema-valid structured content, but
        # never check error results: flag it, and say why in plain words.
        text += (
            " This reply is marked as an error only because the tool's original"
            " result can't be shown again; the write itself did happen."
        )
        return _reply(outcome, [*content, _text(text)], is_error=True)
    # Some clients (Claude Code, Claude Desktop) give the model only the
    # structured content when there is any, so the note must be inside it too.
    noted = {**structured, NOTE: text}
    if NOTE not in structured and _fits(noted, output_schema):
        shown = [_text(json.dumps(noted, indent=2))]
        return _reply(outcome, [*shown, _text(text)], is_error=False, structured=noted)
    # The schema has no room for the note: an error result is shown as text by
    # every client, so the model reads both the record and the note.
    text += (
        " This reply is marked as an error only so that this note reaches you; the"
        " write itself did happen."
    )
    return _reply(outcome, [*content, _text(text)], is_error=True)


def _kept(row: ActionRow) -> tuple[list[ContentBlock], dict[str, JsonValue] | None]:
    # The evidence is a kept result only if store_result kept one and no probe
    # replaced it since.
    evidence = row.evidence
    kept = evidence.get(KEPT) if isinstance(evidence, dict) else None
    if not isinstance(kept, dict):
        return [], None
    texts = kept.get("texts")
    content: list[ContentBlock] = [
        _text(json.dumps(value, indent=2))
        for value in (texts if isinstance(texts, list) else [])
    ]
    structured = kept.get("structured")
    return content, structured if isinstance(structured, dict) else None


def _found(
    record: object, schema: dict[str, object] | None
) -> tuple[list[ContentBlock], dict[str, JsonValue] | None]:
    # The record the probe found stands in for the lost result only when it has
    # the shape the tool promises.
    if schema is None or not isinstance(record, dict) or not _fits(record, schema):
        return [], None
    return [_text(json.dumps(record, indent=2))], record


def _fits(
    structured: dict[str, JsonValue] | None, schema: dict[str, object] | None
) -> bool:
    if schema is None:
        return True
    if structured is None:
        return False
    try:
        jsonschema.validate(structured, schema)
    except (jsonschema.ValidationError, jsonschema.SchemaError):
        return False
    return True


def _error_content(extras: "CallExtras", server: str) -> list[ContentBlock]:
    # Labelled, so the model doesn't mistake the upstream's words for Oncer's.
    last = extras.last_result
    if last is None or not last.is_error:
        return []
    return [
        _text(f"Reply from {server} (not from Oncer): {block.text}")
        if isinstance(block, TextContent)
        else block
        for block in last.content
    ]


def _definitive_reason(error: BaseException) -> str:
    if isinstance(error, NotAToolResultError):
        return f" {str(error).capitalize()}."
    return ""


def _reply(
    outcome: OncerResult[CallToolResult],
    content: list[ContentBlock],
    *,
    is_error: bool,
    structured: dict[str, JsonValue] | None = None,
) -> CallToolResult:
    status = {
        "action_id": outcome.action_id,
        "status": outcome.status.value,
        "external_ref": outcome.external_ref,
        "attempts": outcome.attempts,
        "needs_human": outcome.needs_human,
    }
    return CallToolResult(
        content=content,
        structured_content=structured,
        is_error=is_error,
        meta={RESULT_META: status},
    )


def _refusal(text: str) -> CallToolResult:
    return CallToolResult(content=[_text(text)], is_error=True)


def _text(text: str) -> TextContent:
    return TextContent(type="text", text=text)


def _names(key: Sequence[str]) -> str:
    if len(key) == 1:
        return key[0]
    return ", ".join(key[:-1]) + f" and {key[-1]}"
