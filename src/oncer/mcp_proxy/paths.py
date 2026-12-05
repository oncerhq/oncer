"""Paths into tool arguments and results: `email`, `contact.email`, `items[0].id`."""

import re
from collections.abc import Mapping, Sequence

_PART = re.compile(r"([A-Za-z_][A-Za-z0-9_\-]*)|\[(\d+)\]")

PathPart = str | int


class PathError(LookupError):
    """A path that doesn't parse, or doesn't lead anywhere in a value."""


def parse_path(text: str) -> tuple[PathPart, ...]:
    """Split a path into its names and list indexes; "" is the value itself."""
    parts: list[PathPart] = []
    position = 0
    while position < len(text):
        if parts and text[position] == ".":
            position += 1
        match = _PART.match(text, position)
        if match is None:
            raise PathError(f"can't read the path {text!r} at position {position}")
        name, index = match.groups()
        parts.append(name if name is not None else int(index))
        position = match.end()
    return tuple(parts)


def follow(value: object, path: str) -> object:
    """The part of `value` that `path` points to, or raise PathError."""
    current = value
    for part in parse_path(path):
        if isinstance(part, int):
            if not isinstance(current, Sequence) or isinstance(current, str):
                raise PathError(f"{path!r}: expected a list before [{part}]")
            if part >= len(current):
                raise PathError(f"{path!r}: the list has no item {part}")
            current = current[part]
        else:
            if not isinstance(current, Mapping) or part not in current:
                raise PathError(f"{path!r}: no {part!r} here")
            current = current[part]
    return current
