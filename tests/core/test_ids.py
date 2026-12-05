import random
import re
from datetime import UTC, datetime, timedelta, timezone

import pytest
from hypothesis import given
from hypothesis import strategies as st

from oncer.core.errors import InvalidBusinessKeysError, InvalidLeaseKeysError
from oncer.core.ids import (
    derive_action_id,
    derive_lease_key,
    payload_hash,
    time_bucket,
)

ACTION_ID = re.compile(r"^act_[a-z2-7]{26}$")

# Computed by a separate script: "act_" + the first 26 characters of the lowercase
# base32 SHA-256 of the canonical JSON of {type, keys, bucket}. If these change,
# every existing ledger would be re-keyed: never update them to make a test pass.
GOLDEN = [
    (
        ("hubspot.create_contact", {"email": "carlos@example.com"}, None),
        "act_slq2wlfl2kk3z6rlvrqc7nld6k",
    ),
    (
        ("crm.create_opportunity", {"phone": "+5511999990000", "lead_id": 883}, None),
        "act_fxojykbgvsnxz7ambqg6gorkkr",
    ),
    (
        ("email.send_reminder", {"lead_id": 883}, "2026-12-02"),
        "act_ihotmjgvvoghccqp46easl5anh",
    ),
    (
        ("crm.flag", {"vip": True, "name": "José"}, "2026-12-02T10"),
        "act_wprhavdie4czz2lcrboxmly7wq",
    ),
]

# Empty and whitespace-only strings are invalid keys, so they are not generated here.
non_blank_text = st.text().filter(lambda text: text.strip() != "")
key_values = st.one_of(non_blank_text, st.integers(), st.booleans())
key_dicts = st.dictionaries(st.text(min_size=1), key_values, min_size=1, max_size=6)


@pytest.mark.parametrize(("arguments", "expected"), GOLDEN)
def test_golden_vectors(
    arguments: tuple[str, dict[str, object], str | None], expected: str
) -> None:
    assert derive_action_id(*arguments) == expected


@given(key_dicts, st.randoms())
def test_key_order_does_not_change_the_id(
    keys: dict[str, object], rng: random.Random
) -> None:
    items = list(keys.items())
    rng.shuffle(items)
    assert derive_action_id("t", keys) == derive_action_id("t", dict(items))


@given(key_dicts, st.one_of(st.none(), st.text()))
def test_ids_are_deterministic_and_well_formed(
    keys: dict[str, object], bucket: str | None
) -> None:
    first = derive_action_id("demo.create", keys, bucket)
    assert first == derive_action_id("demo.create", keys, bucket)
    assert ACTION_ID.match(first)


def test_type_keys_and_bucket_each_change_the_id() -> None:
    base = derive_action_id("demo.create", {"email": "a@example.com"}, None)
    assert derive_action_id("demo.update", {"email": "a@example.com"}, None) != base
    assert derive_action_id("demo.create", {"email": "b@example.com"}, None) != base
    assert derive_action_id("demo.create", {"mail": "a@example.com"}, None) != base
    assert derive_action_id("demo.create", {"email": "a@example.com"}, "x") != base


def test_values_are_not_normalised() -> None:
    lower = derive_action_id("t", {"email": "a@example.com"})
    assert derive_action_id("t", {"email": "A@example.com"}) != lower
    assert derive_action_id("t", {"id": 1}) != derive_action_id("t", {"id": "1"})
    assert derive_action_id("t", {"id": 1}) != derive_action_id("t", {"id": True})


@pytest.mark.parametrize(
    "keys",
    [
        {},
        {"amount": 1.0},
        {"email": None},
        {"contact": {"email": "a@example.com"}},
        {"emails": ["a@example.com"]},
        {"": "x"},
        {1: "x"},
    ],
)
def test_rejects_unusable_business_keys(keys: dict[object, object]) -> None:
    with pytest.raises(InvalidBusinessKeysError):
        derive_action_id("t", keys)  # type: ignore[arg-type]


def test_rejects_an_empty_action_type() -> None:
    with pytest.raises(InvalidBusinessKeysError, match="action_type"):
        derive_action_id("", {"email": "a@example.com"})


@given(st.dictionaries(st.text(), st.integers()), st.randoms())
def test_payload_hash_ignores_key_order(
    payload: dict[str, int], rng: random.Random
) -> None:
    items = list(payload.items())
    rng.shuffle(items)
    assert payload_hash(payload) == payload_hash(dict(items))


def test_payload_hash_detects_any_change() -> None:
    base = payload_hash({"email": "a@example.com", "name": "Carlos"})
    assert payload_hash({"email": "a@example.com", "name": "Carla"}) != base
    assert payload_hash({"email": "a@example.com"}) != base
    assert payload_hash({"amount": 1}) != payload_hash({"amount": 1.0})


def test_payload_hash_rejects_nan() -> None:
    with pytest.raises(ValueError):
        payload_hash({"amount": float("nan")})


@pytest.mark.parametrize(
    ("granularity", "expected"),
    [("hour", "2026-12-02T10"), ("day", "2026-12-02")],
)
def test_time_bucket_formats(granularity: str, expected: str) -> None:
    moment = datetime(2026, 12, 2, 10, 59, 59, tzinfo=UTC)
    assert time_bucket(granularity, moment) == expected  # type: ignore[arg-type]


def test_time_bucket_uses_utc() -> None:
    sao_paulo = timezone(timedelta(hours=-3))
    assert time_bucket("day", datetime(2026, 12, 2, 22, 0, tzinfo=sao_paulo)) == (
        "2026-12-03"
    )


def test_crossing_a_bucket_boundary_changes_the_id_by_design() -> None:
    keys = {"lead_id": 883}
    before = time_bucket("hour", datetime(2026, 12, 2, 10, 59, 59, tzinfo=UTC))
    after = time_bucket("hour", datetime(2026, 12, 2, 11, 0, 0, tzinfo=UTC))
    assert derive_action_id("t", keys, before) != derive_action_id("t", keys, after)


def test_time_bucket_rejects_naive_datetimes_and_unknown_granularity() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        time_bucket("hour", datetime(2026, 12, 2, 10))
    with pytest.raises(ValueError, match="granularity"):
        time_bucket("week", datetime(2026, 12, 2, tzinfo=UTC))  # type: ignore[arg-type]


@pytest.mark.parametrize("payload", [{"when": object()}, {1: "x"}, {"raw": b"bytes"}])
def test_payload_hash_rejects_values_that_are_not_json(payload: object) -> None:
    with pytest.raises(TypeError):
        payload_hash(payload)


@pytest.mark.parametrize("blank", ["", " ", "   ", "\t", "\n", "\u00a0", " \t\r\n "])
def test_rejects_empty_and_whitespace_only_values(blank: str) -> None:
    with pytest.raises(InvalidBusinessKeysError, match="'email' must not be blank"):
        derive_action_id("t", {"email": blank})


def test_blank_value_is_rejected_even_next_to_a_valid_key() -> None:
    with pytest.raises(InvalidBusinessKeysError, match="'email'"):
        derive_action_id("t", {"lead_id": 883, "email": ""})


def test_values_with_surrounding_spaces_are_kept_as_is() -> None:
    padded = derive_action_id("t", {"email": " a@example.com "})
    assert padded != derive_action_id("t", {"email": "a@example.com"})


def test_lease_key_golden_vector() -> None:
    # Pinned: changing it would let old and new workers lock different keys.
    assert derive_lease_key("account:acme:ana") == "res_a4f5g7di4hoe6likq7sk7icscg"


def test_lease_keys_are_hashed_stable_and_distinct() -> None:
    first = derive_lease_key("account:a")
    assert first == derive_lease_key("account:a")
    assert first != derive_lease_key("account:b")
    assert first.startswith("res_")
    assert len(first) == len("res_") + 26
    assert "account" not in first


@pytest.mark.parametrize("bad", ["", "   ", 7, None, ["account:a"]])
def test_lease_keys_must_be_non_blank_text(bad: object) -> None:
    with pytest.raises(InvalidLeaseKeysError):
        derive_lease_key(bad)
