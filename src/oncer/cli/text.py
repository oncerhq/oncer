"""Plain-text layout for CLI output: tables and wrapped paragraphs."""

from collections.abc import Sequence


def table(
    rows: Sequence[Sequence[str]], *, indent: int = 0, numbers: bool = False
) -> list[str]:
    """Columns two spaces apart; with `numbers`, all but the first right-aligned."""
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    pad = " " * indent
    return [
        pad
        + "  ".join(
            cell.rjust(width) if numbers and i > 0 else cell.ljust(width)
            for i, (cell, width) in enumerate(zip(row, widths, strict=True))
        ).rstrip()
        for row in rows
    ]


def wrap(text: str, *, indent: int, hang: int = 0, width: int = 80) -> list[str]:
    """Wrap words to `width`; lines after the first get `hang` extra spaces."""
    lines: list[str] = []
    current = ""
    for word in text.split():
        margin = indent if not lines else indent + hang
        if current and margin + len(current) + 1 + len(word) > width:
            lines.append(" " * margin + current)
            current = word
        else:
            current = f"{current} {word}" if current else word
    if current:
        lines.append(" " * (indent if not lines else indent + hang) + current)
    return lines
