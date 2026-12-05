"""docs/demo.tape: the README GIF runs real commands, with the agreed look."""

import re
import shlex
import struct
from pathlib import Path

from oncer.cli import _parser

DOCS = Path(__file__).resolve().parents[2] / "docs"
TAPE = DOCS / "demo.tape"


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


def test_the_tape_has_the_agreed_look() -> None:
    text = TAPE.read_text()
    for setting in (
        "Set FontSize 20",
        "Set WindowBar Colorful",
        "Set BorderRadius 14",
        "Set Margin 48",
        "Set Padding 32",
        "Set LineHeight 1.4",
        'Set MarginFill "docs/assets/gif-bg.png"',
        "Output docs/demo.gif",
        "Output docs/demo.mp4",
    ):
        assert setting in text.splitlines(), setting
    assert 'Set FontFamily "Geist Mono"' in text.splitlines()
    assert '"background": "#171717"' in text
    assert text.count("#34D399") == 2  # green and bright green: the accent only


def test_the_background_image_matches_the_frame() -> None:
    text = TAPE.read_text()
    width = int(re.search(r"^Set Width (\d+)$", text, re.M).group(1))  # type: ignore[union-attr]
    height = int(re.search(r"^Set Height (\d+)$", text, re.M).group(1))  # type: ignore[union-attr]
    header = (DOCS / "assets" / "gif-bg.png").read_bytes()[16:24]
    assert struct.unpack(">II", header) == (width, height)
