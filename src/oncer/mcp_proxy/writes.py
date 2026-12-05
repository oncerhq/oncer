"""Write tools: each configured tool is an Oncer action around the upstream call."""

import logging
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import cast

from mcp import Client
from mcp.shared.dispatcher import ProgressFnT
from mcp.shared.exceptions import MCPError
from mcp_types import CallToolResult, InputRequiredResult, RequestParamsMeta
from pydantic import JsonValue

from oncer.action import Action
from oncer.core.context import Context
from oncer.core.errors import InvalidBusinessKeysError, PayloadConflictError
from oncer.core.models import Mode
from oncer.core.results import AgentMessages, ProbeResult
from oncer.core.spec import ActionSpec
from oncer.mcp_proxy import replies
from oncer.mcp_proxy.config import ProbeRule, WriteTool
from oncer.mcp_proxy.normalize import Normalizer, normalize_value, normalized
from oncer.mcp_proxy.paths import PathError, follow
from oncer.mcp_proxy.upstream import (
    NotAToolResultError,
    UncertainToolError,
    UpstreamToolError,
    classify_upstream_error,
    result_json,
    result_text,
    uncertain_pattern,
)
from oncer.store.base import LedgerStore

logger = logging.getLogger("oncer.mcp_proxy")

ACTION_ID_META = "io.oncer/action_id"
_PROTOCOL_META_PREFIX = "io.modelcontextprotocol/"
_PROGRESS_META_KEYS = frozenset({"progress_token", "progressToken"})

Arguments = dict[str, JsonValue]
ToolReply = CallToolResult | InputRequiredResult


@dataclass
class CallExtras:
    """One downstream call: what it brings besides arguments, and what it saw."""

    meta: dict[str, object] = field(default_factory=dict)
    progress: ProgressFnT | None = None
    attempts: int = 0
    probes: int = 0
    last_result: CallToolResult | None = None
    """The upstream's last answer to the write (a result or an error result)."""
    error: BaseException | None = None
    """The last exception the upstream call raised, if any."""
    sent_arguments: Arguments | None = None
    """The arguments as the model sent them; the ledger sees them normalized."""
    found_record: object = None
    """The one record a probe matched during this call (or, for a repeat, a
    read-only lookup). Kept in memory for the reply only, never stored."""


_EXTRAS: ContextVar[CallExtras] = ContextVar("oncer_mcp_call")


def forwarded_meta(meta: Mapping[str, object] | None) -> dict[str, object]:
    """The downstream `_meta` worth passing on: not the protocol's own keys."""
    return {
        key: value
        for key, value in (meta or {}).items()
        if not key.startswith(_PROTOCOL_META_PREFIX) and key not in _PROGRESS_META_KEYS
    }


class GuardedWrite:
    """One write tool, run through the ledger."""

    def __init__(
        self,
        config: WriteTool,
        upstream: Client,
        store: LedgerStore,
        mode: Mode,
        messages: AgentMessages,
        *,
        output_schema: dict[str, object] | None = None,
        writes_allowed: bool = True,
    ) -> None:
        self.config = config
        self.output_schema = output_schema
        self.mode = mode
        self._upstream = upstream
        self._store = store
        self._messages = messages
        self._writes_allowed = writes_allowed
        self._uncertain = uncertain_pattern(config.uncertain_errors)
        self.server = replies.server_name(upstream)
        self._action: Action[CallToolResult] | None = Action(
            self._send, self._spec(), mode, store
        )

    @property
    def action(self) -> Action[CallToolResult]:
        """The Oncer action behind this tool."""
        if self._action is None:
            raise RuntimeError(f"the {self.config.tool} write was closed")
        return self._action

    def close(self) -> None:
        """Let the action go now. It and this object refer to each other, so
        without this it outlives the session until garbage collection, and a
        shadow report in the same process would see its type declared twice."""
        self._action = None

    async def call(self, arguments: Arguments, extras: CallExtras) -> ToolReply:
        """Run the write as the mode says, and build the reply the model sees."""
        extras.sent_arguments = arguments
        identified = cast(Arguments, normalized(arguments, self.config.normalize))
        token = _EXTRAS.set(extras)
        try:
            if self.mode is Mode.SHADOW:
                return await self._shadow(identified)
            return await self._enforce(identified, extras)
        finally:
            _EXTRAS.reset(token)

    async def _shadow(self, arguments: Arguments) -> ToolReply:
        # The caller gets exactly what the upstream sent, whatever Oncer recorded.
        try:
            outcome = await self.action(arguments)
        except (UpstreamToolError, UncertainToolError) as error:
            return error.result
        except NotAToolResultError as error:
            if error.reply is None:
                raise
            return error.reply
        assert isinstance(outcome, CallToolResult)  # shadow returns the value as is
        return outcome

    async def _enforce(self, arguments: Arguments, extras: CallExtras) -> ToolReply:
        missing = self._missing_key(arguments)
        if missing is not None:
            return replies.not_sent_missing_key(
                self.config.key, missing, server=self.server
            )
        try:
            outcome = await self.action.run(arguments)
        except InvalidBusinessKeysError as error:
            return replies.not_sent_bad_key(self.config.key, error, server=self.server)
        except PayloadConflictError as error:
            return replies.not_sent_conflict(self.config.key, error, server=self.server)
        rejected = extras.error
        if isinstance(rejected, MCPError) and classify_upstream_error(rejected):
            raise rejected  # the upstream's own protocol error, as it sent it
        row = await self._store.get(outcome.action_id)
        if replies.repeat_needs_record(outcome, row, extras, self.output_schema):
            extras.found_record = await self._look_up(arguments)
        return replies.write_reply(
            outcome, row, extras, self._messages, self.output_schema, server=self.server
        )

    def _missing_key(self, arguments: Arguments) -> str | None:
        for path in self.config.key:
            try:
                follow(arguments, path)
            except PathError:
                return path
        return None

    def _spec(self) -> ActionSpec:
        write = self.config
        return ActionSpec(
            action_type=write.action_type,
            connector="mcp",
            keys=self._keys,
            probe=None if write.probe is None else self._probe,
            external_ref=None if write.external_ref is None else self._external_ref,
            classify_error=classify_upstream_error,
            visibility_delay=write.visibility_delay,
            sensitive_fields=_sensitive_fields(write.sensitive_fields),
            store_payload=write.store_payload,
            auto_retry_after_not_found=write.auto_retry_after_not_found,
            lease_ttl=write.lease_ttl,
            lease_wait=write.lease_wait,
            result_evidence=replies.kept_result if write.store_result else None,
        )

    def _keys(self, arguments: Arguments) -> dict[str, object]:
        return {path: follow(arguments, path) for path in self.config.key}

    def _external_ref(self, result: CallToolResult) -> str | None:
        assert self.config.external_ref is not None
        ref = follow(result_json(result), self.config.external_ref)
        return None if ref is None else str(ref)

    async def _send(self, arguments: Arguments, ctx: Context) -> CallToolResult:
        if not self._writes_allowed:
            raise RuntimeError("this session may only run probes, never writes")
        extras = _EXTRAS.get(None) or CallExtras()
        extras.attempts += 1
        # The upstream gets the model's own spelling, not the normalized one.
        original = extras.sent_arguments
        sent = dict(arguments if original is None else original)
        meta = dict(extras.meta)
        inject = self.config.inject_key
        # Shadow mode never changes what the upstream receives.
        if inject is not None and self.mode is Mode.ENFORCE:
            if inject.argument is not None:
                sent[inject.argument] = ctx.action_id
            if inject.meta:
                meta[ACTION_ID_META] = ctx.action_id
        try:
            result = await self._upstream.session.call_tool(
                self.config.tool,
                sent,
                read_timeout_seconds=self.config.timeout,
                progress_callback=extras.progress,
                meta=cast(RequestParamsMeta, meta) if meta else None,
                allow_input_required=True,
            )
        except BaseException as error:
            extras.error = error
            raise
        if not isinstance(result, CallToolResult):
            raise NotAToolResultError(result)
        extras.last_result = result
        if result.is_error:
            if self._uncertain and self._uncertain.search(result_text(result)):
                raise UncertainToolError(result)
            raise UpstreamToolError(result)
        return result

    async def _probe(self, arguments: Arguments) -> ProbeResult:
        rule = self.config.probe
        assert rule is not None
        extras = _EXTRAS.get(None)
        if extras is not None:
            extras.probes += 1
        original = None if extras is None else extras.sent_arguments
        result = await self._upstream.session.call_tool(
            rule.tool,
            _probe_arguments(rule, arguments if original is None else original),
            read_timeout_seconds=self.config.timeout,
        )
        if not isinstance(result, CallToolResult) or result.is_error:
            raise ProbeToolError(f"the probe tool {rule.tool} returned an error")
        verdict, record = _judge(
            rule, arguments, result_json(result), self.config.normalize
        )
        if extras is not None and verdict.kind == "found":
            extras.found_record = record
        return verdict

    async def _look_up(self, arguments: Arguments) -> object:
        """The record the probe finds now, for showing a repeat's result; read-only.

        None if there's no probe, or it errors, finds nothing or finds several.
        """
        rule = self.config.probe
        if rule is None:
            return None
        extras = _EXTRAS.get(None)
        original = None if extras is None else extras.sent_arguments
        try:
            result = await self._upstream.session.call_tool(
                rule.tool,
                _probe_arguments(rule, arguments if original is None else original),
                read_timeout_seconds=self.config.timeout,
            )
            if not isinstance(result, CallToolResult) or result.is_error:
                return None
            verdict, record = _judge(
                rule, arguments, result_json(result), self.config.normalize
            )
        except Exception as error:
            # Only the reply's shape depends on it; the write is already settled.
            logger.warning(
                "oncer-mcp-proxy: looking up a repeat's record failed (%s)",
                type(error).__name__,
            )
            return None
        return record if verdict.kind == "found" else None


class ProbeToolError(Exception):
    """The probe tool failed or answered in a shape the rule can't read."""


def _probe_arguments(rule: ProbeRule, arguments: Arguments) -> dict[str, object]:
    mapped = {name: follow(arguments, path) for name, path in rule.arguments.items()}
    return {**rule.fixed_arguments, **mapped}


def _judge(
    rule: ProbeRule,
    arguments: Arguments,
    data: object,
    normalize: Mapping[str, Normalizer] | None = None,
) -> tuple[ProbeResult, object]:
    """0 matching records: not found; 1: found (with the record); more: ambiguous."""
    try:
        records = follow(data, rule.results)
    except PathError as error:
        raise ProbeToolError(f"the probe result has no list at {error}") from None
    if not isinstance(records, list):
        raise ProbeToolError(f"the probe result at {rule.results!r} isn't a list")
    rules = normalize or {}
    # A record field matched against a normalized argument is compared normalized.
    wanted = {
        field: (follow(arguments, path), rules.get(path))
        for field, path in rule.match.items()
    }
    matching = [record for record in records if _matches(record, wanted)]
    refs = [_ref(rule, record) for record in matching]
    evidence = {"probe_tool": rule.tool, "matching": len(matching)}
    if not matching:
        return ProbeResult.not_found(evidence=evidence), None
    if len(matching) > 1:
        return ProbeResult.ambiguous(evidence={**evidence, "refs": refs}), None
    return ProbeResult.found(external_ref=refs[0], evidence=evidence), matching[0]


def _matches(
    record: object, wanted: Mapping[str, tuple[object, Normalizer | None]]
) -> bool:
    for path, (value, rule) in wanted.items():
        try:
            found = follow(record, path)
        except PathError:
            return False
        if rule is not None:
            found, value = normalize_value(rule, found), normalize_value(rule, value)
        if found != value:
            return False
    return True


def _ref(rule: ProbeRule, record: object) -> str | None:
    if rule.external_ref is None:
        return None
    try:
        ref = follow(record, rule.external_ref)
    except PathError:
        return None
    return None if ref is None else str(ref)


def _sensitive_fields(names: list[str]) -> tuple[str, ...]:
    # The payload is stored as {"arguments": {...}}: a dotted path from the tool's
    # arguments needs that prefix there, and none in a kept result.
    fields: list[str] = []
    for name in names:
        fields.append(name)
        if "." in name:
            fields.append(f"arguments.{name}")
    return tuple(fields)
