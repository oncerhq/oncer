"""The MCP commands in the README, the docs and the examples run as written."""

import json
import re
import shlex
import tomllib
from pathlib import Path

import pytest

from oncer.cli import _parser
from oncer.mcp_proxy.config import load_config

REPO = Path(__file__).resolve().parents[2]
EXAMPLES = REPO / "examples" / "mcp_proxy"
README = REPO / "README.md"
PROXY_PAGE = REPO / "docs" / "mcp-proxy.md"


def shell_lines(markdown: str) -> list[str]:
    blocks = re.findall(r"```bash\n(.*?)```", markdown, re.S)
    lines = [
        line.split("  #")[0].strip() for block in blocks for line in block.splitlines()
    ]
    return [line for line in lines if line and not line.startswith("#")]


def documented_commands() -> list[list[str]]:
    readme = [line for line in shell_lines(README.read_text()) if "mcp" in line]
    lines = [
        *readme,
        *shell_lines(PROXY_PAGE.read_text()),
        *shell_lines((EXAMPLES / "README.md").read_text()),
    ]
    commands = [shlex.split(line) for line in lines]
    desktop_configs = [
        (EXAMPLES / "claude_desktop_config.json").read_text(),
        *re.findall(r"```json\n(.*?)```", PROXY_PAGE.read_text(), re.S),
    ]
    for text in desktop_configs:
        for server in json.loads(text)["mcpServers"].values():
            commands.append([server["command"], *server["args"]])
    upstream = tomllib.loads((EXAMPLES / "oncer-mcp.toml").read_text())["upstream"]
    commands.append([upstream["command"], *upstream["args"]])
    header = (EXAMPLES / "oncer-mcp.toml").read_text().split("\n\n")[0]
    for line in header.splitlines():
        text = line.lstrip("# ").split("  #")[0].strip()
        if text.startswith(("uv ", "oncer ")):
            commands.append(shlex.split(text))
    return commands


def without_launcher(argv: list[str]) -> list[str]:
    """`claude mcp add NAME -- CMD...` runs CMD."""
    if argv[:3] == ["claude", "mcp", "add"]:
        return argv[argv.index("--") + 1 :]
    return argv


def needs_mcp(argv: list[str]) -> bool:
    return "mcp-proxy" in argv or "apps.demo_crm.mcp_server" in argv


def has_mcp_extra(argv: list[str]) -> bool:
    if argv[0] == "uvx":
        return any("oncer[mcp]" in arg for arg in argv)
    if argv[0] == "uv":
        return "--all-extras" in argv or any(
            a == "--extra" and b == "mcp" for a, b in zip(argv, argv[1:], strict=False)
        )
    return True  # plain `oncer ...`, after `pip install 'oncer[mcp]'`


def oncer_arguments(argv: list[str]) -> list[str] | None:
    return argv[argv.index("oncer") + 1 :] if "oncer" in argv else None


COMMANDS = [without_launcher(argv) for argv in documented_commands()]


def test_commands_were_found() -> None:
    assert sum(needs_mcp(argv) for argv in COMMANDS) >= 8


@pytest.mark.parametrize("argv", COMMANDS, ids=" ".join)
def test_each_command_has_the_mcp_extra_and_valid_arguments(argv: list[str]) -> None:
    if needs_mcp(argv):
        assert has_mcp_extra(argv), "uv drops extras unless asked: add --extra mcp"
    arguments = oncer_arguments(argv)
    if arguments is not None:
        _parser().parse_args(arguments)  # exits on an unknown flag
        if "--config" in arguments:
            config = Path(arguments[arguments.index("--config") + 1])
            if not config.is_absolute() and config.parts[0] == "examples":
                load_config(REPO / config, {})


def test_the_example_enforces_and_shows_shadow_as_an_option() -> None:
    text = (EXAMPLES / "oncer-mcp.toml").read_text()
    assert load_config(EXAMPLES / "oncer-mcp.toml", {}).mode == "enforce"
    assert '# mode = "shadow"' in text


def test_the_example_treats_respellings_of_its_key_as_one_write() -> None:
    [write] = load_config(EXAMPLES / "oncer-mcp.toml", {}).write
    assert write.normalize == {"email": "lower", "name": "casefold-strip"}
