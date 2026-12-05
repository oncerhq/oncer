import subprocess
import sys
from pathlib import Path

import pytest

from oncer.mcp_proxy.config import (
    DEFAULT_UNCERTAIN_ERRORS,
    ConfigError,
    ProxyConfig,
    load_config,
)
from oncer.mcp_proxy.paths import PathError, follow, parse_path

FULL = """
store = "sqlite:///ledger.db"
mode = "shadow"

[upstream]
command = "crm-mcp"
args = ["--stdio"]
env = { CRM_TOKEN = "${CRM_TOKEN}", REGION = "eu" }

[[write]]
tool = "create_opportunity"
key = ["email"]
type = "crm.create_opportunity"
sensitive_fields = ["phone"]
external_ref = "id"
timeout = 20
inject_key = { argument = "idempotency_key", meta = true }

[write.probe]
tool = "search_opportunities"
arguments = { email = "email" }
fixed_arguments = { limit = 5 }
results = "results"
match = { email = "email" }
external_ref = "id"

[[write]]
tool = "book_slot"
key = ["patient_id", "date", "slot"]
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "oncer-mcp.toml"
    path.write_text(text)
    return path


def test_a_full_config_loads_with_defaults_filled_in(tmp_path: Path) -> None:
    config = load_config(write(tmp_path, FULL), {"CRM_TOKEN": "t0k3n"})
    assert config.mode == "shadow"
    assert config.upstream.env == {"CRM_TOKEN": "t0k3n", "REGION": "eu"}
    create = config.write_tool("create_opportunity")
    assert create is not None and create.probe is not None
    assert create.action_type == "crm.create_opportunity"
    assert create.probe.fixed_arguments == {"limit": 5}
    book = config.write_tool("book_slot")
    assert book is not None
    assert book.action_type == "mcp.book_slot"
    assert (book.timeout, book.visibility_delay, book.lease_ttl) == (60.0, 5.0, 30.0)
    assert book.uncertain_errors == list(DEFAULT_UNCERTAIN_ERRORS)
    assert (book.store_payload, book.store_result, book.probe) == (False, False, None)
    assert config.write_tool("search_opportunities") is None


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("[upstream]\n", "upstream: set either command (stdio) or url"),
        (
            '[upstream]\ncommand = "x"\nurl = "http://h/mcp"\n',
            "upstream: set either command",
        ),
        ('[upstream]\nurl = "http://h"\nargs = ["a"]\n', "args, env and cwd need"),
        (
            '[upstream]\ncommand = "x"\n[[write]]\ntool = "t"\nkey = []\n',
            "write.0.key: List should have at least 1 item",
        ),
        (
            '[upstream]\ncommand = "x"\n[[write]]\ntool = "t"\nkey = ["a b"]\n',
            "write.0.key: can't read the path 'a b'",
        ),
        (
            '[upstream]\ncommand = "x"\n[[write]]\ntool = "t"\nkey = ["a"]\n'
            '[[write]]\ntool = "t"\nkey = ["b"]\n',
            "each write tool once; repeated: ['t']",
        ),
        (
            '[upstream]\ncommand = "x"\n[[write]]\ntool = "t"\nkey = ["a"]\n'
            "inject_key = {}\n",
            "write.0.inject_key: set argument, meta = true, or both",
        ),
        (
            '[upstream]\ncommand = "x"\n[[write]]\ntool = "t"\nkey = ["a"]\n'
            "timeout = 0\n",
            "write.0.timeout: Input should be greater than 0",
        ),
        ('[upstream]\ncommand = "x"\nmode = "loud"\n', "upstream.mode: Extra inputs"),
    ],
)
def test_problems_are_one_line_and_name_the_field(
    tmp_path: Path, text: str, problem: str
) -> None:
    with pytest.raises(ConfigError) as error:
        load_config(write(tmp_path, text), {})
    assert problem in str(error.value)
    assert "\n" not in str(error.value)


def test_values_are_never_echoed_in_errors(tmp_path: Path) -> None:
    text = '[upstream]\nurl = "http://h/mcp"\nheaders = { Authorization = 12345 }\n'
    with pytest.raises(ConfigError) as error:
        load_config(write(tmp_path, text), {})
    assert "upstream.headers.Authorization" in str(error.value)
    assert "12345" not in str(error.value)


def test_missing_environment_values_are_named_not_guessed(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"upstream.env.CRM_TOKEN uses \$\{CRM"):
        load_config(write(tmp_path, FULL), {})


def test_missing_and_unreadable_files(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="no config file at"):
        load_config(tmp_path / "nope.toml")
    with pytest.raises(ConfigError, match="can't read"):
        load_config(write(tmp_path, "upstream = ["))


def test_headers_expand_from_the_environment(tmp_path: Path) -> None:
    text = (
        '[upstream]\nurl = "http://h/mcp"\n'
        'headers = { Authorization = "Bearer ${TOKEN}", X-Team = "ops" }\n'
    )
    config = load_config(write(tmp_path, text), {"TOKEN": "s3cr3t"})
    assert config.upstream.headers == {
        "Authorization": "Bearer s3cr3t",
        "X-Team": "ops",
    }
    assert ProxyConfig.model_validate(
        {"upstream": {"url": "http://h", "headers": {"A": "${TOKEN}"}}}
    ).upstream.headers == {"A": "${TOKEN}"}  # only load_config expands


@pytest.mark.parametrize(
    ("path", "parts"),
    [
        ("", ()),
        ("email", ("email",)),
        ("contact.email", ("contact", "email")),
        ("items[0].id", ("items", 0, "id")),
        ("[2]", (2,)),
        ("a-b", ("a-b",)),
    ],
)
def test_paths_parse(path: str, parts: tuple[str | int, ...]) -> None:
    assert parse_path(path) == parts


@pytest.mark.parametrize("path", ["a b", "a..b", ".a", "a[x]", "a.", "a[0"])
def test_bad_paths_say_where(path: str) -> None:
    with pytest.raises(PathError, match="can't read the path"):
        parse_path(path)


def test_follow() -> None:
    value = {"items": [{"id": "c_1"}], "n": 1, "text": "abc"}
    assert follow(value, "items[0].id") == "c_1"
    assert follow(value, "") == value
    for missing in ("items[1]", "nope", "n.x", "text[0]"):
        with pytest.raises(PathError):
            follow(value, missing)


def test_the_core_and_the_cli_never_import_the_mcp_sdk() -> None:
    code = (
        "import sys, oncer, oncer.cli\n"
        "loaded = sorted(m for m in sys.modules if m.split('.')[0] in"
        " ('mcp', 'mcp_types', 'httpx2'))\n"
        "assert not loaded, loaded"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


REPO = Path(__file__).resolve().parents[2]


def test_the_example_config_loads() -> None:
    config = load_config(REPO / "examples" / "mcp_proxy" / "oncer-mcp.toml", {})
    assert [w.tool for w in config.write] == ["create_opportunity"]


def test_the_readme_config_loads(tmp_path: Path) -> None:
    readme = (REPO / "README.md").read_text()
    section = readme[readme.index("## Use with MCP") :]
    snippet = section.split("```toml\n", 1)[1].split("```", 1)[0]
    config = load_config(write(tmp_path, snippet), {"CRM_TOKEN": "t"})
    [create] = config.write
    assert create.probe is not None and create.probe.tool == "search_contacts"
