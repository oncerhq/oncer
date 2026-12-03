"""Real processes: a worker killed mid-call, and 20 workers racing on one action."""

import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import oncer
from oncer import config
from oncer.core.models import ActionRow, ListFilter
from oncer.core.status import Status

WORKER = Path(__file__).with_name("process_worker.py")
LEASE_TTL = 1.0

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="uses SIGKILL and POSIX process semantics"
)


def start(*args: Path | str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, str(WORKER), *map(str, args)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


async def stored_actions(store_url: str) -> list[ActionRow]:
    oncer.configure(store=store_url)
    try:
        store = await config.current_store()
        return await store.list(ListFilter())
    finally:
        await config.close_current_store()
        oncer.configure()


def wait_for(path: Path, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline:
            raise TimeoutError(f"{path.name} never appeared")
        time.sleep(0.02)


@pytest.mark.parametrize(
    ("crash_mode", "resolved_by", "attempts"),
    [
        # Killed after the effect: the probe finds it, nothing is retried.
        ("crash_after_effect", "probe", 1),
        # Killed before the effect: the probe says not_found, so it retries once.
        ("crash_before_effect", "response", 2),
    ],
)
def test_killed_worker_is_recovered_and_resolved_without_a_duplicate(
    tmp_path: Path, store_url: str, crash_mode: str, resolved_by: str, attempts: int
) -> None:
    effects, marker = tmp_path / "effects.txt", tmp_path / "m"

    crashing = start(store_url, effects, crash_mode, marker)
    wait_for(marker)
    os.kill(crashing.pid, signal.SIGKILL)
    crashing.communicate(timeout=30)
    assert crashing.returncode == -signal.SIGKILL
    time.sleep(LEASE_TTL + 0.3)  # the dead worker's lease expires

    restarted = start(store_url, effects, "normal")
    stdout, stderr = restarted.communicate(timeout=60)

    assert restarted.returncode == 0, stderr
    assert stdout.split()[0] == "COMMITTED"
    assert "oncer: recovered 1 stuck action" in stderr
    assert effects.read_text().splitlines() == ["carlos@example.com"]
    (row,) = asyncio.run(stored_actions(store_url))
    assert (row.status, row.resolved_by, row.attempts) == (
        Status.COMMITTED,
        resolved_by,
        attempts,
    )


def test_twenty_processes_produce_exactly_one_effect(
    tmp_path: Path, store_url: str
) -> None:
    effects, go = tmp_path / "effects.txt", tmp_path / "go"

    workers = [start(store_url, effects, "slow", "", go) for _ in range(20)]
    time.sleep(1.0)  # let every interpreter start and wait at the barrier
    go.write_text("go")
    outputs = [worker.communicate(timeout=120) for worker in workers]

    for worker, (_, stderr) in zip(workers, outputs, strict=True):
        assert worker.returncode == 0, stderr
        assert "database is locked" not in stderr
    assert effects.read_text().splitlines() == ["carlos@example.com"]
    for stdout, _ in outputs:
        status, in_progress = stdout.split()
        # Losers see the result, or the "in progress" message while it runs.
        assert status == "COMMITTED" or (status == "UNKNOWN" and in_progress == "True")
