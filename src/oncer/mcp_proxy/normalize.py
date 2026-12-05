"""Key normalization: which spellings of an identifying argument count as the same.

Applied only to what identifies a write (the action ID, the payload check, probe
matching), never to what the upstream receives.
"""

import copy
from collections.abc import Callable, Mapping
from typing import Literal

from oncer.mcp_proxy.paths import parse_path

Normalizer = Literal["lower", "strip", "casefold-strip"]


def _strip(text: str) -> str:
    return " ".join(text.split())


_RULES: dict[Normalizer, Callable[[str], str]] = {
    "lower": str.lower,
    "strip": _strip,  # trim, and collapse runs of whitespace to one space
    "casefold-strip": lambda text: _strip(text).casefold(),
}


def normalize_value(rule: Normalizer, value: object) -> object:
    """`value` normalized by `rule`; anything but a string is left as it is."""
    return _RULES[rule](value) if isinstance(value, str) else value


def normalized(arguments: object, rules: Mapping[str, Normalizer]) -> object:
    """A copy of `arguments` with each path in `rules` normalized. Missing paths
    are left alone: the missing-key check reports them."""
    if not rules:
        return arguments
    result = copy.deepcopy(arguments)
    for path, rule in rules.items():
        *parents, last = parse_path(path)
        holder: object = result
        try:
            for part in parents:
                holder = holder[part]  # type: ignore[index]
            holder[last] = normalize_value(rule, holder[last])  # type: ignore[index]
        except (KeyError, IndexError, TypeError):
            continue
    return result
