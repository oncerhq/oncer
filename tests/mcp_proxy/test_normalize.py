"""Key normalization: spellings that count as the same write."""

from pathlib import Path

import pytest
from mcp_proxy_support import CREATE, GUARD, PROBE, ledger, oncer_line, proxied, status

from oncer.mcp_proxy.config import ProxyConfig
from oncer.mcp_proxy.normalize import normalize_value, normalized
from oncer.store.base import LedgerStore

__all__ = ["ledger"]  # the fixture

NORMALIZED = {
    **CREATE,
    "key": ["email", "name"],
    "normalize": {"email": "lower", "name": "casefold-strip"},
}


@pytest.mark.parametrize(
    ("rule", "value", "expected"),
    [
        ("lower", "Ana@Example.COM", "ana@example.com"),
        ("strip", "  Website   redesign ", "Website redesign"),
        ("casefold-strip", " Website  REDESIGN\t", "website redesign"),
        ("casefold-strip", "Straße", "strasse"),
        ("lower", 42, 42),
    ],
)
def test_rules(rule: str, value: object, expected: object) -> None:
    assert normalize_value(rule, value) == expected  # type: ignore[arg-type]


def test_only_the_named_paths_change_and_the_input_is_left_alone() -> None:
    arguments = {"contact": {"email": "A@B.C"}, "name": " X ", "note": " Keep "}
    result = normalized(arguments, {"contact.email": "lower", "missing": "lower"})
    assert result == {"contact": {"email": "a@b.c"}, "name": " X ", "note": " Keep "}
    assert arguments["contact"] == {"email": "A@B.C"}


def config(write: dict[str, object]) -> ProxyConfig:
    return ProxyConfig.model_validate({"upstream": {"command": "x"}, "write": [write]})


def test_only_key_arguments_can_be_normalized() -> None:
    with pytest.raises(ValueError, match="normalize names phone, which isn't in key"):
        config({"tool": "t", "key": ["email"], "normalize": {"phone": "lower"}})
    with pytest.raises(ValueError, match="normalize.email"):
        config({"tool": "t", "key": ["email"], "normalize": {"email": "upper"}})


async def test_a_respelled_repeat_is_the_same_write_and_the_original_is_sent(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    async with proxied(tmp_path, ledger, NORMALIZED) as p:
        first = await p.create("Ana@Example.com", "Website redesign")
        again = await p.create("ana@example.com", "website  Redesign ")
        other = await p.create("ana@example.com", "Support contract")
    assert status(again)["action_id"] == status(first)["action_id"]
    assert oncer_line(again).startswith(f"{GUARD} this write was already done earlier")
    assert status(other)["action_id"] != status(first)["action_id"]
    sent = [call["arguments"] for call in p.state.calls("create_record")]
    assert sent == [
        {"email": "Ana@Example.com", "name": "Website redesign"},
        {"email": "ana@example.com", "name": "Support contract"},
    ]


async def test_the_probe_matches_records_by_the_normalized_key(
    tmp_path: Path, ledger: LedgerStore
) -> None:
    probe = {**PROBE, "match": {"email": "email", "name": "name"}}
    async with proxied(tmp_path, ledger, {**NORMALIZED, "probe": probe}) as p:
        p.state.queue("create_record", "drop_after_write")
        first = await p.create("ana@example.com", "Website Redesign")
        # Saved as sent; found by a call spelled differently.
        again = await p.create("ana@example.com", " website redesign")
    assert status(first)["status"] == "COMMITTED"
    assert "a check of the system found it" in oncer_line(first)
    assert status(again)["action_id"] == status(first)["action_id"]
    assert [r.name for r in p.state.records()] == ["Website Redesign"]
