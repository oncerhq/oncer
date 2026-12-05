"""The proxy's TOML config: the upstream server, and which tools are writes."""

import os
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    field_validator,
    model_validator,
)

from oncer.mcp_proxy.normalize import Normalizer
from oncer.mcp_proxy.paths import PathError, parse_path

DEFAULT_UNCERTAIN_ERRORS = ("timed out", "timeout", "connection reset", "503", "504")
_ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class ConfigError(Exception):
    """A config problem, explained in one line (values are never echoed)."""


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def _check_path(text: str) -> str:
    try:
        parse_path(text)
    except PathError as error:
        raise ValueError(str(error)) from None
    return text


class InjectKey(_Strict):
    """Where to pass the action ID to an upstream that supports idempotency keys."""

    argument: str | None = None
    """An argument name the tool accepts, e.g. "idempotency_key"."""
    meta: bool = False
    """Also send it in the request's `_meta` under `io.oncer/action_id`."""

    @model_validator(mode="after")
    def _somewhere(self) -> "InjectKey":
        if self.argument is None and not self.meta:
            raise ValueError("set argument, meta = true, or both")
        return self


class ProbeRule(_Strict):
    """An upstream read tool that tells whether a write's effect exists."""

    tool: str = Field(min_length=1)
    arguments: dict[str, str] = Field(default_factory=dict)
    """Probe argument name = path into the write's arguments."""
    fixed_arguments: dict[str, JsonValue] = Field(default_factory=dict)
    results: str = ""
    """Path to the list of records in the probe's result ("" = the result is one)."""
    match: dict[str, str] = Field(default_factory=dict)
    """Record field path = path into the write's arguments; others don't count."""
    external_ref: str | None = None
    """Path to the record's ID inside a matching record."""

    @field_validator("results", "external_ref")
    @classmethod
    def _paths(cls, value: str | None) -> str | None:
        return value if value is None else _check_path(value)

    @field_validator("arguments", "match")
    @classmethod
    def _paths_in_mappings(cls, value: dict[str, str]) -> dict[str, str]:
        for key, path in value.items():
            _check_path(key)
            _check_path(path)
        return value


class WriteTool(_Strict):
    """One upstream tool whose calls go through the ledger."""

    tool: str = Field(min_length=1)
    key: list[str] = Field(min_length=1)
    """The arguments that identify the write: they alone form the action ID."""
    type: str | None = None
    """The action type; defaults to mcp.<tool>. Changing it changes the IDs."""
    sensitive_fields: list[str] = Field(default_factory=list)
    store_payload: bool = False
    store_result: bool = False
    external_ref: str | None = None
    """Path to the created record's ID in the tool's result."""
    timeout: float = Field(60.0, gt=0)
    visibility_delay: float = Field(5.0, ge=0)
    lease_ttl: float = Field(30.0, gt=0)
    lease_wait: float = Field(10.0, ge=0)
    auto_retry_after_not_found: int = Field(2, ge=0)
    uncertain_errors: list[str] = Field(
        default_factory=lambda: list(DEFAULT_UNCERTAIN_ERRORS)
    )
    """Error-result text (whole words or numbers, any case) that means "unknown"."""
    inject_key: InjectKey | None = None
    probe: ProbeRule | None = None
    normalize: dict[str, Normalizer] = Field(default_factory=dict)
    """Key arguments whose spellings count as the same: lower, strip (trim and
    collapse spaces), or casefold-strip (both)."""

    @model_validator(mode="after")
    def _normalize_only_keys(self) -> "WriteTool":
        extra = sorted(set(self.normalize) - set(self.key))
        if extra:
            raise ValueError(
                f"normalize names {', '.join(extra)}, which isn't in key; only key"
                " arguments are normalized"
            )
        return self

    @field_validator("key")
    @classmethod
    def _paths(cls, value: list[str]) -> list[str]:
        for path in value:
            _check_path(path)
        return value

    @field_validator("sensitive_fields")
    @classmethod
    def _field_names(cls, value: list[str]) -> list[str]:
        for name in value:
            if any(isinstance(part, int) for part in parse_path(_check_path(name))):
                raise ValueError(
                    f"{name!r}: name a field (phone) or a dotted path"
                    " (contact.phone), without list positions"
                )
        return value

    @field_validator("external_ref")
    @classmethod
    def _ref_path(cls, value: str | None) -> str | None:
        return value if value is None else _check_path(value)

    @property
    def action_type(self) -> str:
        """The action type the ledger records."""
        return self.type or f"mcp.{self.tool}"


class UpstreamConfig(_Strict):
    """The upstream MCP server: a command to run (stdio), or a URL."""

    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _one_transport(self) -> "UpstreamConfig":
        if (self.command is None) == (self.url is None):
            raise ValueError("set either command (stdio) or url (Streamable HTTP)")
        if self.url is None and self.headers:
            raise ValueError("headers need url")
        if self.command is None and (self.args or self.env or self.cwd):
            raise ValueError("args, env and cwd need command")
        return self


class ProxyConfig(_Strict):
    """The whole config file."""

    upstream: UpstreamConfig
    store: str | None = None
    mode: Literal["enforce", "shadow"] = "enforce"
    write: list[WriteTool] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique(self) -> "ProxyConfig":
        for label, values in (
            ("tool", [w.tool for w in self.write]),
            ("type", [w.action_type for w in self.write]),
        ):
            repeated = sorted({v for v in values if values.count(v) > 1})
            if repeated:
                raise ValueError(f"each write {label} once; repeated: {repeated}")
        return self

    def write_tool(self, name: str) -> WriteTool | None:
        """The write config for upstream tool `name`, if it is a write."""
        return next((w for w in self.write if w.tool == name), None)


def load_config(path: Path, environ: Mapping[str, str] | None = None) -> ProxyConfig:
    """Read and check the config; `${NAME}` in env/header values comes from environ."""
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"no config file at {path}") from None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"can't read {path}: {error}") from None
    try:
        config = ProxyConfig.model_validate(raw)
    except ValidationError as error:
        raise ConfigError(f"{path}: {_first_problem(error)}") from None
    return _expand(config, os.environ if environ is None else environ)


def _first_problem(error: ValidationError) -> str:
    # The message and location only: input values may be secrets.
    first = error.errors(include_input=False, include_url=False)[0]
    where = ".".join(str(part) for part in first["loc"])
    message = first["msg"].removeprefix("Value error, ")
    more = f" (and {error.error_count() - 1} more)" if error.error_count() > 1 else ""
    return f"{where}: {message}{more}" if where else f"{message}{more}"


def _expand(config: ProxyConfig, environ: Mapping[str, str]) -> ProxyConfig:
    upstream = config.upstream
    expanded = upstream.model_copy(
        update={
            "env": {
                k: _expand_value(v, f"upstream.env.{k}", environ)
                for k, v in upstream.env.items()
            },
            "headers": {
                k: _expand_value(v, f"upstream.headers.{k}", environ)
                for k, v in upstream.headers.items()
            },
        }
    )
    return config.model_copy(update={"upstream": expanded})


def _expand_value(value: str, where: str, environ: Mapping[str, str]) -> str:
    def lookup(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in environ:
            raise ConfigError(f"{where} uses ${{{name}}}, which isn't set")
        return environ[name]

    return _ENV_REFERENCE.sub(lookup, value)
