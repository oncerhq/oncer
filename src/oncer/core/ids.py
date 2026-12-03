"""Deterministic action IDs and payload hashes."""

import base64
import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Literal

from pydantic import JsonValue

from oncer.core.errors import InvalidBusinessKeysError, InvalidLeaseKeysError

BusinessKeyValue = str | int | bool

TimeBucket = Literal["hour", "day"]

_ACTION_ID_PREFIX = "act_"
_LEASE_KEY_PREFIX = "res_"
_ACTION_ID_HASH_LENGTH = 26


def canonical_json(value: object) -> str:
    """Serialise JSON data the same way every time: sorted keys, no spaces, no NaN.

    Raises TypeError for anything that is not JSON data, and ValueError for NaN.
    """
    _require_text_keys(value)
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _require_text_keys(value: object) -> None:
    # json.dumps silently turns {1: "x"} into {"1": "x"}; two payloads must not collide.
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"JSON object keys must be text, got {key!r}")
            _require_text_keys(item)
    elif isinstance(value, list | tuple):
        for item in value:
            _require_text_keys(item)


def validate_business_keys(keys: Mapping[str, object]) -> dict[str, BusinessKeyValue]:
    """Return `keys` if every value is a non-blank str, an int or a bool, else raise."""
    if not isinstance(keys, Mapping) or not keys:
        raise InvalidBusinessKeysError("declare at least one business key")
    validated: dict[str, BusinessKeyValue] = {}
    for name, value in keys.items():
        if not isinstance(name, str) or not name:
            raise InvalidBusinessKeysError(f"business key names must be text: {name!r}")
        # Floats are rejected because 1 and 1.0 would silently give different IDs.
        if not isinstance(value, str | int | bool):
            raise InvalidBusinessKeysError(
                f"business key {name!r} must be str, int or bool, "
                f"got {type(value).__name__}"
            )
        # A blank value (e.g. a missing email) would give every such action one ID.
        if isinstance(value, str) and not value.strip():
            raise InvalidBusinessKeysError(f"business key {name!r} must not be blank")
        validated[name] = value
    return validated


def derive_action_id(
    action_type: str, keys: Mapping[str, object], bucket: str | None = None
) -> str:
    """Derive the action ID from the action type, business keys and time bucket.

    Example: derive_action_id("hubspot.create_contact", {"email": "a@example.com"})
    """
    if not action_type:
        raise InvalidBusinessKeysError("action_type must not be empty")
    business_keys: dict[str, JsonValue] = dict(validate_business_keys(keys))
    document: dict[str, JsonValue] = {
        "type": action_type,
        "keys": business_keys,
        "bucket": bucket,
    }
    return _ACTION_ID_PREFIX + _short_hash(document)


def derive_lease_key(shared_key: object) -> str:
    """Hash a declared shared-resource key (e.g. "account:x") into its lease key.

    Only the hash is stored or logged, because raw keys may contain personal data.
    """
    if not isinstance(shared_key, str) or not shared_key.strip():
        raise InvalidLeaseKeysError("shared lease keys must be non-blank strings")
    return _LEASE_KEY_PREFIX + _short_hash({"lease": shared_key})


def _short_hash(document: JsonValue) -> str:
    digest = hashlib.sha256(canonical_json(document).encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii")
    return encoded[:_ACTION_ID_HASH_LENGTH].lower()


def payload_hash(payload: object) -> str:
    """Return the SHA-256 hex digest of the original (unredacted) payload."""
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def time_bucket(granularity: TimeBucket, moment: datetime) -> str:
    """Return the UTC bucket containing `moment`, e.g. "2026-12-02T10" for "hour".

    The bucket is part of the action ID, so the same keys in a new bucket give a
    new ID by design: use a bucket only when "once per period" is the intent.
    """
    if moment.utcoffset() is None:
        raise ValueError("moment must be timezone-aware")
    utc = moment.astimezone(UTC)
    day = f"{utc.year:04d}-{utc.month:02d}-{utc.day:02d}"
    if granularity == "day":
        return day
    if granularity == "hour":
        return f"{day}T{utc.hour:02d}"
    raise ValueError(f"unknown time bucket granularity: {granularity!r}")
