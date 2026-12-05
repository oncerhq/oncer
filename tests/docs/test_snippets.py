"""Every code sample in the README and the docs runs, or parses, as shown."""

import os
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from apps.demo_crm.server import running_crm
from oncer.cli import _parser
from oncer.mcp_proxy.config import load_config

REPO = Path(__file__).resolve().parents[2]
DOCS = REPO / "docs"
SNIPPETS = DOCS / "snippets"
# Only the pages in the repository: local, untracked notes aren't documentation.
PAGES = sorted(
    REPO / name
    for name in subprocess.run(
        ["git", "ls-files", "docs/*.md"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
)
FENCE = re.compile(r"^```(\w*)\n(.*?)^```", re.MULTILINE | re.DOTALL)

OFFLINE = {
    "quickstart.py": "COMMITTED c_1\n"
    "The action completed. You may confirm it to the user.\n",
    "errors.py": "not-an-email: FAILED\nblocked@example.com: FAILED\n"
    "slow@example.com: UNKNOWN\n",
    "resolve.py": "UNKNOWN True\nDo not call this tool again. The result could not be"
    " confirmed automatically and needs a person to check it. Tell the user it is"
    " unconfirmed.\nCOMMITTED\n",
    "keys.py": "True\nCOMMITTED\nPayloadConflictError\nCOMMITTED\n",
    "shadow.py": "c_1\nc_2\n",
    "leases.py": "['COMMITTED', 'COMMITTED']\n",
}


def run_snippet(name: str, cwd: Path, **env: str) -> subprocess.CompletedProcess[str]:
    environ = {k: v for k, v in os.environ.items() if not k.startswith("ONCER_")}
    return subprocess.run(
        [sys.executable, str(SNIPPETS / name)],
        cwd=cwd,
        env={**environ, **env},
        capture_output=True,
        text=True,
        timeout=120,
    )


def blocks(path: Path, language: str) -> list[str]:
    return [body for lang, body in FENCE.findall(path.read_text()) if lang == language]


@pytest.mark.parametrize("name", sorted(OFFLINE))
def test_offline_snippets_print_what_their_comments_say(
    name: str, tmp_path: Path
) -> None:
    finished = run_snippet(name, tmp_path)
    assert finished.returncode == 0, finished.stderr
    assert finished.stdout == OFFLINE[name]
    assert "Traceback" not in finished.stderr


def test_every_python_snippet_is_tested() -> None:
    online = {"probe_api.py", "probe_browser.py"}
    assert {path.name for path in SNIPPETS.glob("*.py")} == set(OFFLINE) | online


@pytest.fixture
def crm_url() -> Iterator[str]:
    with (
        tempfile.TemporaryDirectory() as folder,
        running_crm(Path(folder) / "crm.db", log_level="critical") as url,
    ):
        yield url


def test_the_api_probe_settles_a_lost_response(crm_url: str, tmp_path: Path) -> None:
    finished = run_snippet("probe_api.py", tmp_path, CRM_URL=crm_url)
    assert finished.returncode == 0, finished.stderr
    assert finished.stdout == "COMMITTED 1\n"


def test_the_browser_probe_settles_a_lost_response(
    crm_url: str, tmp_path: Path
) -> None:
    finished = run_snippet("probe_browser.py", tmp_path, CRM_URL=crm_url)
    missing = "Executable doesn't exist" in finished.stderr
    if missing and not os.environ.get("ONCER_REQUIRE_BROWSER"):
        pytest.skip("run `uv run playwright install chromium` for browser tests")
    assert finished.returncode == 0, finished.stderr
    assert finished.stdout == "COMMITTED 1\n"


@pytest.mark.parametrize(
    "path",
    [SNIPPETS / "oncer-mcp.toml", REPO / "examples/mcp_proxy/oncer-mcp.toml"],
    ids=lambda path: path.parent.name,
)
def test_proxy_configs_load(path: Path) -> None:
    config = load_config(path, environ={"CRM_TOKEN": "token"})
    assert config.write and config.write[0].probe is not None


@pytest.mark.parametrize("page", PAGES, ids=lambda page: page.name)
def test_doc_pages_include_python_and_toml_rather_than_inline_it(page: Path) -> None:
    for language in ("python", "toml"):
        for body in blocks(page, language):
            assert body.strip().startswith('--8<-- "snippets/'), (page.name, body)


def test_readme_python_is_a_tested_snippet() -> None:
    snippets = {path.read_text() for path in SNIPPETS.glob("*.py")}
    readme = blocks(REPO / "README.md", "python")
    assert readme
    for body in readme:
        assert body in snippets, body


def shell_commands(path: Path) -> Iterator[list[str]]:
    for body in [*blocks(path, "bash"), *blocks(path, "sh")]:
        for line in body.splitlines():
            words = shlex.split(line, comments=True)
            if words[:1] == ["oncer"]:
                yield words[1:]


@pytest.mark.parametrize("page", [REPO / "README.md", *PAGES], ids=lambda p: p.name)
def test_every_oncer_command_shown_parses(page: Path) -> None:
    for words in shell_commands(page):
        if words[:1] == ["bench"]:
            continue  # its arguments belong to the benchmark
        # Placeholders such as <action_id> stand for any value.
        _parser().parse_args(["x" if w.startswith("<") else w for w in words])


@pytest.mark.parametrize("page", [REPO / "README.md", *PAGES], ids=lambda p: p.name)
def test_no_placeholder_is_lost_as_html(page: Path) -> None:
    prose = FENCE.sub("", page.read_text())
    prose = re.sub(r"`[^`]*`", "", prose)
    assert re.findall(r"<[a-z_]+>", prose) == [], "write &lt;name&gt; or use `code`"
