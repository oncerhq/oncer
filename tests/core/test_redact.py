import copy
import json

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import JsonValue

from oncer.core.redact import (
    REDACTED,
    is_sensitive_key,
    redact,
    redact_text,
    sensitive_values,
)

# Fake secrets in real formats; none of these are live credentials.
SECRET_VALUES = {
    "bearer": "Bearer abc.DEF-123_~+/xyz=",
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N",
    "stripe_live": "sk_live_51HxAbCdEfGhIjKlMnOpQr",
    "stripe_test": "sk_test_4eC39HqLyjWDarjtT1zdp7dc",
    "stripe_restricted": "rk_live_51HxAbCdEfGhIjKl",
    "github": "ghp_1234567890abcdefghijABCDEFGHIJ123456",
    "github_fine_grained": "github_pat_11ABCDEFG0123456789_abcdefghijklmnop",
    "slack": "xoxb-123456789012-123456789012-AbCdEfGhIjKlMnOp",
    "aws": "AKIAIOSFODNN7EXAMPLE",
    "private_key": (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEA7\n"
        "-----END RSA PRIVATE KEY-----"
    ),
}


@pytest.mark.parametrize(
    "key",
    [
        "password",
        "Password",
        "user_password",
        "passwd",
        "client_secret",
        "access_token",
        "refreshToken",
        "api_key",
        "X-Api-Key",
        "APIKEY",
        "Authorization",
        "set-cookie",
        "Cookie",
        "private_key",
        "privateKey",
        "credential",
        "aws_credentials",
    ],
)
def test_built_in_sensitive_key_names(key: str) -> None:
    assert is_sensitive_key(key)
    assert redact({key: "s3cr3t"}, ()).value == {key: REDACTED}


@pytest.mark.parametrize("key", ["email", "name", "phone", "notes", "lead_id"])
def test_ordinary_keys_are_kept(key: str) -> None:
    assert not is_sensitive_key(key)
    assert redact({key: "visible"}, ()).value == {key: "visible"}


def test_substring_matching_over_redacts_on_purpose() -> None:
    assert redact({"max_tokens": 512}, ()).value == {"max_tokens": REDACTED}


def test_sensitive_keys_are_found_at_any_depth_and_inside_lists() -> None:
    data = {"request": {"headers": [{"Authorization": "Bearer x"}, {"Accept": "*/*"}]}}
    assert redact(data, ()).value == {
        "request": {"headers": [{"Authorization": REDACTED}, {"Accept": "*/*"}]}
    }


def test_a_sensitive_key_redacts_its_whole_value() -> None:
    data = {"credentials": {"user": "a", "nested": [1, 2]}}
    assert redact(data, ()).value == {"credentials": REDACTED}


def test_bare_declared_field_matches_at_any_depth() -> None:
    data = {"phone": "1", "contact": {"phone": "2"}, "items": [{"phone": "3"}]}
    assert redact(data, ["phone"]).value == {
        "phone": REDACTED,
        "contact": {"phone": REDACTED},
        "items": [{"phone": REDACTED}],
    }


def test_dotted_declared_field_matches_from_the_root_only() -> None:
    data = {"contact": {"phone": "1"}, "owner": {"contact": {"phone": "2"}}}
    assert redact(data, ["contact.phone"]).value == {
        "contact": {"phone": REDACTED},
        "owner": {"contact": {"phone": "2"}},
    }


def test_dollar_prefixed_field_matches_from_the_root_only() -> None:
    data = {"phone": "1", "contact": {"phone": "2"}}
    assert redact(data, ["$.phone"]).value == {
        "phone": REDACTED,
        "contact": {"phone": "2"},
    }


def test_dotted_paths_walk_through_lists() -> None:
    data = {"items": [{"ssn": "1", "sku": "a"}, {"ssn": "2", "sku": "b"}]}
    assert redact(data, ["items.ssn"]).value == {
        "items": [{"ssn": REDACTED, "sku": "a"}, {"ssn": REDACTED, "sku": "b"}]
    }


@pytest.mark.parametrize("field", ["", "a..b", "$.", ".phone"])
def test_rejects_malformed_declared_fields(field: str) -> None:
    with pytest.raises(ValueError, match="invalid sensitive field"):
        redact({}, [field])


def test_rejects_a_bare_string_as_the_field_list() -> None:
    with pytest.raises(TypeError, match="list of names"):
        redact({"phone": "1"}, "phone")


@pytest.mark.parametrize(("name", "secret"), SECRET_VALUES.items())
def test_secret_looking_values_are_masked_anywhere(name: str, secret: str) -> None:
    message = f"upstream said: {secret} (retry later)"
    redacted = redact({"error": message, "notes": [secret]}, ()).value
    assert secret not in json.dumps(redacted)
    assert redact_text(message).value == f"upstream said: {REDACTED} (retry later)"


def test_truncated_private_key_is_masked_to_the_end() -> None:
    text = "key: -----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC"
    assert redact_text(text).value == f"key: {REDACTED}"


def test_ordinary_text_is_untouched() -> None:
    text = "Created contact for carlos@example.com, token count 12, Bearer of news"
    assert redact_text("Created contact for carlos@example.com").value == (
        "Created contact for carlos@example.com"
    )
    assert "carlos@example.com" in redact_text(text).value


def test_scalars_pass_through() -> None:
    assert redact([1, 2.5, True, None, "x"], ()).value == [1, 2.5, True, None, "x"]


def test_tuples_become_lists() -> None:
    assert redact({"pair": ("a", "b")}, ()).value == {"pair": ["a", "b"]}


@pytest.mark.parametrize("value", [{1: "x"}, {"when": object()}, {b"raw"}])
def test_rejects_values_that_are_not_json(value: object) -> None:
    with pytest.raises(TypeError):
        redact(value, ())


def test_input_is_never_modified() -> None:
    data = {"password": "p", "contact": {"phone": "1", "tags": ["Bearer abc"]}}
    original = copy.deepcopy(data)
    redact(data, ["phone"])
    assert data == original


json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(),
    lambda children: (
        st.lists(children, max_size=4)
        | st.dictionaries(st.text(max_size=8), children, max_size=4)
    ),
    max_leaves=20,
)


@given(json_values)
def test_redaction_is_idempotent(value: JsonValue) -> None:
    once = redact(value, ["phone", "contact.email"]).value
    assert redact(once, ["phone", "contact.email"]).value == once


@given(
    json_values,
    st.sampled_from(["password", "api_key", "Authorization", "phone"]),
    st.lists(st.text(min_size=1, max_size=6), min_size=1, max_size=4),
)
def test_a_planted_secret_never_survives(
    value: JsonValue, sensitive_key: str, path: list[str]
) -> None:
    secret = "PLANTED-0d6f1c2e-SECRET"
    nested: JsonValue = {sensitive_key: secret}
    for segment in reversed(path):
        nested = {segment: [nested, value]}
    output = json.dumps(redact(nested, ["phone"]).value)
    assert secret not in output


def test_redact_text_masks_known_values_longest_first() -> None:
    text = "phone +5511999990000 rejected (prefix +5511)"
    masked = redact_text(text, ["+5511", "+5511999990000"]).value
    assert masked == f"phone {REDACTED} rejected (prefix {REDACTED})"


def test_sensitive_values_collects_declared_and_builtin_fields() -> None:
    payload = {
        "contact": {"phone": "+5511999990000", "name": "Carlos"},
        "api_token": "tok-123456",
        "ids": [{"phone": 551199999}],
        "flag": {"phone": True},
        "short": {"phone": "1"},
    }
    assert sensitive_values(payload, ["phone"]) == {
        "+5511999990000",
        "tok-123456",
        "551199999",
    }


def test_sensitive_values_takes_whole_subtrees() -> None:
    payload = {"secret": {"a": "alpha-value", "b": ["beta-value"]}}
    assert sensitive_values(payload, []) == {"alpha-value", "beta-value"}


def test_known_numeric_values_are_masked_in_text() -> None:
    known = sensitive_values(
        {"phone": 5511999990000, "amount": 1234.5}, ["phone", "amount"]
    )
    masked = redact_text("phone 5511999990000 rejected, amount 1234.5", known).value
    assert masked == f"phone {REDACTED} rejected, amount {REDACTED}"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("pin 1234 rejected", f"pin {REDACTED} rejected"),
        ("order-1234: bad", f"order-{REDACTED}: bad"),
        ("(1234)", f"({REDACTED})"),
        ("1234", REDACTED),
        ("order 12345 failed", "order 12345 failed"),
        ("id A1234 and 1234B", "id A1234 and 1234B"),
        ("field_1234 missing", "field_1234 missing"),
    ],
)
def test_known_values_are_masked_only_as_whole_tokens(text: str, expected: str) -> None:
    assert redact_text(text, ["1234"]).value == expected


def test_known_values_with_symbols_are_matched_literally() -> None:
    masked = redact_text("bad phone +55 (11) 9999-0000.", ["+55 (11) 9999-0000"]).value
    assert masked == f"bad phone {REDACTED}."
    assert redact_text("a.b", ["a*b"]).value == "a.b"


def test_error_message_stays_readable_after_masking() -> None:
    known = sensitive_values({"name": "Ann", "email": "ann@example.com"}, ["email"])
    masked = redact_text("Annotation failed for ann@example.com", known).value
    assert masked == f"Annotation failed for {REDACTED}"


def test_empty_sensitive_values_are_kept_and_real_ones_hidden() -> None:
    data = {
        "phone": "",
        "notes": None,
        "password": "",
        "contact": {"phone": "+55 11 99999-0000", "notes": "private"},
    }
    assert redact(data, ["phone", "notes"]).value == {
        "phone": "",
        "notes": None,
        "password": "",
        "contact": {"phone": REDACTED, "notes": REDACTED},
    }
