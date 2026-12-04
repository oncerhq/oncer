"""Redaction of secrets and declared sensitive fields: the one place it happens."""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from pydantic import JsonValue

REDACTED = "[REDACTED]"

MIN_MASKED_VALUE_LENGTH = 4

_SENSITIVE_KEY_PARTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "apikey",
    "authorization",
    "cookie",
    "privatekey",
    "credential",
)

_SECRET_VALUE = re.compile(
    "|".join(
        [
            r"(?i:\bbearer\s+[a-z0-9\-._~+/]+=*)",
            r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*",
            r"\b[sr]k_(?:live|test)_[A-Za-z0-9]+",
            r"\bghp_[A-Za-z0-9]+",
            r"\bgithub_pat_[A-Za-z0-9_]+",
            r"\bxox[abp]-[A-Za-z0-9-]+",
            r"\bAKIA[0-9A-Z]{16}\b",
            # A truncated key (no END line) is still redacted to the end of the text.
            r"(?s:-----BEGIN [A-Z ]*PRIVATE KEY-----.*?"
            r"(?:-----END [A-Z ]*PRIVATE KEY-----|\Z))",
        ]
    )
)


@dataclass(frozen=True, slots=True)
class RedactedJson:
    """JSON data that has been through `redact()`; the only JSON the ledger stores."""

    value: JsonValue


@dataclass(frozen=True, slots=True)
class RedactedText:
    """Text that has been through `redact_text()`, e.g. an error message."""

    value: str


@dataclass(frozen=True)
class _FieldRules:
    anywhere: frozenset[str]
    from_root: frozenset[tuple[str, ...]]


def redact(value: object, sensitive_fields: Iterable[str]) -> RedactedJson:
    """Return a redacted copy of JSON data; the input is never modified.

    `sensitive_fields` is required so no call can forget the action's declared
    fields; pass () only when the data has no user content.
    `sensitive_fields`: a bare name ("phone") matches that key at any depth; a dotted
    path ("contact.phone") or a "$."-prefixed path ("$.phone") matches from the root.
    """
    rules = _parse_field_rules(sensitive_fields)
    return RedactedJson(_redact_value(value, (), rules))


def redact_text(text: str, known_values: Iterable[str] = ()) -> RedactedText:
    """Mask secret-looking values inside text, plus whole-token `known_values`.

    Pass `sensitive_values(payload, fields)` as `known_values` so an error message
    that echoes a declared field (e.g. "invalid phone +55...") is masked too.
    """
    values = sorted({value for value in known_values if value}, key=len, reverse=True)
    if not values:
        return RedactedText(_mask_secrets(text))
    # Longest first, so a value containing a shorter one is masked whole. Values
    # match only as whole tokens: "1234" is masked in "id 1234", not in "12345".
    alternatives = "|".join(re.escape(value) for value in values)
    pattern = rf"(?<![0-9A-Za-z_])(?:{alternatives})(?![0-9A-Za-z_])"
    return RedactedText(_mask_secrets(re.sub(pattern, REDACTED, text)))


def sensitive_values(value: object, sensitive_fields: Iterable[str]) -> frozenset[str]:
    """Return the text of every value `redact()` would hide, for masking free text.

    Numbers are included as their text (551199 -> "551199"); booleans are not.
    Values shorter than MIN_MASKED_VALUE_LENGTH are skipped: masking "1" or "no"
    everywhere would destroy messages without protecting anything real.
    """
    rules = _parse_field_rules(sensitive_fields)
    found: set[str] = set()
    _collect_sensitive(value, (), rules, found)
    return frozenset(text for text in found if len(text) >= MIN_MASKED_VALUE_LENGTH)


def is_sensitive_key(key: str) -> bool:
    """Return True if a key's name alone marks its value as a secret."""
    normalised = key.lower().replace("-", "").replace("_", "")
    return any(part in normalised for part in _SENSITIVE_KEY_PARTS)


def _mask_secrets(text: str) -> str:
    return _SECRET_VALUE.sub(REDACTED, text)


def _parse_field_rules(sensitive_fields: Iterable[str]) -> _FieldRules:
    if isinstance(sensitive_fields, str):
        raise TypeError("sensitive_fields must be a list of names, not a string")
    anywhere: set[str] = set()
    from_root: set[tuple[str, ...]] = set()
    for field in sensitive_fields:
        rooted = field.startswith("$.")
        parts = tuple((field[2:] if rooted else field).split("."))
        if not all(parts):
            raise ValueError(f"invalid sensitive field: {field!r}")
        if rooted or len(parts) > 1:
            from_root.add(parts)
        else:
            anywhere.add(parts[0])
    return _FieldRules(frozenset(anywhere), frozenset(from_root))


def _redact_value(
    value: object, path: tuple[str, ...], rules: _FieldRules
) -> JsonValue:
    if isinstance(value, Mapping):
        return {
            _require_text_key(key): _redact_entry(key, item, path, rules)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        # Lists are transparent to paths: "items.ssn" matches every item's ssn.
        return [_redact_value(item, path, rules) for item in value]
    if isinstance(value, str):
        return _mask_secrets(value)
    if value is None or isinstance(value, bool | int | float):
        return value
    raise TypeError(f"cannot redact {type(value).__name__}; convert it to JSON first")


def _redact_entry(
    key: str, value: object, parent: tuple[str, ...], rules: _FieldRules
) -> JsonValue:
    path = (*parent, key)
    # An empty value hides nothing, and keeping it lets probes and readers tell
    # "no phone given" from "a phone we hid".
    if _is_sensitive_entry(key, path, rules) and value not in (None, ""):
        return REDACTED
    return _redact_value(value, path, rules)


def _collect_sensitive(
    value: object, path: tuple[str, ...], rules: _FieldRules, found: set[str]
) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            child = (*path, str(key))
            if _is_sensitive_entry(str(key), child, rules):
                _collect_leaves(item, found)
            else:
                _collect_sensitive(item, child, rules, found)
    elif isinstance(value, list | tuple):
        for item in value:
            _collect_sensitive(item, path, rules, found)


def _collect_leaves(value: object, found: set[str]) -> None:
    if isinstance(value, Mapping):
        for item in value.values():
            _collect_leaves(item, found)
    elif isinstance(value, list | tuple):
        for item in value:
            _collect_leaves(item, found)
    elif isinstance(value, str | int | float) and not isinstance(value, bool):
        found.add(str(value))


def _is_sensitive_entry(key: str, path: tuple[str, ...], rules: _FieldRules) -> bool:
    return key in rules.anywhere or path in rules.from_root or is_sensitive_key(key)


def _require_text_key(key: object) -> str:
    if not isinstance(key, str):
        raise TypeError(f"JSON object keys must be text, got {type(key).__name__}")
    return key
