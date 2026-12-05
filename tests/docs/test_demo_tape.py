"""docs/demo.tape: the README GIF runs real commands, with the agreed look."""

import re
import shlex
from pathlib import Path

from oncer.cli import _parser

TAPE = Path(__file__).resolve().parents[2] / "docs" / "demo.tape"


def shown_commands() -> list[list[str]]:
    """The `oncer ...` commands typed while the recording is visible."""
    commands, hidden = [], False
    for line in TAPE.read_text().splitlines():
        if line in ("Hide", "Show"):
            hidden = line == "Hide"
        typed = re.fullmatch(r'Type "(oncer .*)"', line)
        if typed and not hidden:
            commands.append(shlex.split(typed.group(1))[1:])
    return commands


def test_the_tape_shows_the_three_modes_then_the_timeline() -> None:
    assert shown_commands() == [
        ["demo", "--naive"],
        ["demo", "--check-then-retry"],
        ["demo"],
        ["timeline", "last", "--demo"],
    ]
    for command in shown_commands():
        _parser().parse_args(command)  # exits on an unknown command or option


def test_the_tape_has_the_agreed_look_and_one_place_per_colour() -> None:
    text = TAPE.read_text()
    for setting in (
        "Set FontSize 20",
        "Set WindowBar Colorful",
        "Set BorderRadius 10",
        "Set Margin 40",
        'Set MarginFill "#0F2A21"',
        "Output docs/demo.gif",
        "Output docs/demo.mp4",
    ):
        assert setting in text.splitlines(), setting
    assert text.count("#0F2A21") == 1
    assert text.count("#6EE7B7") == 3  # the theme's cursor, green and bright green
