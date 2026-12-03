"""A worker process for the kill and multi-process tests.

The "external system" is a text file: the action appends one line per effect,
and the probe looks for that line.

Usage: python process_worker.py DB EFFECTS MODE [MARKER] [GO]
MODE is "normal", "slow", "crash_after_effect" or "crash_before_effect". The crash
modes write MARKER and then hang, waiting to be killed. With GO, the worker waits
for that file to exist before calling, so many workers start together.
"""

import asyncio
import sys
import time
from pathlib import Path

import oncer

EMAIL = "carlos@example.com"


def main() -> None:
    db, effects, mode = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
    marker = Path(sys.argv[4]) if len(sys.argv) > 4 else None
    go = Path(sys.argv[5]) if len(sys.argv) > 5 else None

    def recorded() -> list[str]:
        return effects.read_text().splitlines() if effects.exists() else []

    def probe(email: str, ctx: oncer.Context) -> oncer.ProbeResult:
        if email in recorded():
            return oncer.ProbeResult.found(email)
        return oncer.ProbeResult.not_found()

    def effect(email: str) -> None:
        with effects.open("a") as file:
            file.write(email + "\n")

    async def create(email: str, ctx: oncer.Context) -> str:
        if mode == "crash_before_effect":
            hang(marker)
        if mode == "slow":
            await asyncio.sleep(0.3)
        effect(email)
        if mode == "crash_after_effect":
            hang(marker)
        return email

    oncer.configure(store=f"sqlite:///{db}")
    action = oncer.wrap(
        create,
        type="crm.create_contact",
        keys=lambda email: {"email": email},
        probe=probe,
        visibility_delay=0,
        lease_ttl=1.0,
    )
    while go is not None and not go.exists():
        time.sleep(0.01)
    result = asyncio.run(action(EMAIL))
    assert isinstance(result, oncer.OncerResult)
    print(result.status, result.agent_message == oncer.AgentMessages().in_progress)


def hang(marker: Path | None) -> None:
    if marker is not None:
        marker.write_text("started")
    time.sleep(120)


if __name__ == "__main__":
    main()
