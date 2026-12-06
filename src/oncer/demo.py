"""See Oncer work in a few seconds: `oncer demo` (or `python -m oncer.demo`).

An in-memory CRM saves a contact, then never answers, like a timeout after the
write went through. Like many real systems, it shows a new record in search only
after a delay. Three ways to make the same call:

  --naive             on a timeout, call again
  --check-then-retry  on a timeout, search first, then call again
  (default)           Oncer: can't tell yet, so wait out the delay, then check

The Oncer run uses the real executor and a real SQLite ledger, kept in a temporary
folder until the next run, so `oncer timeline last --demo` can show it.
"""

import argparse
import asyncio
import os
import shutil
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

import oncer
from oncer.store import SqliteStore

Mode = Literal["naive", "check-then-retry", "oncer"]
MODES: tuple[Mode, ...] = ("naive", "check-then-retry", "oncer")
TIMELINE_HINT = "See what happened: oncer timeline last --demo"
LABEL_WIDTH = 16


@dataclass(frozen=True)
class Timing:
    """The demo's delays, in seconds; the benchmark's API driver uses the same."""

    response_timeout: float = 0.5
    search_delay: float = 1.0
    """How long a new record takes to show up in the CRM's search."""
    search_wait: float = 1.5
    """Oncer's `visibility_delay`: at least the CRM's search delay."""


class Contact(BaseModel):
    """What the agent wants to create."""

    name: str
    email: str


@dataclass
class _Record:
    id: str
    email: str
    saved_at: float


@dataclass
class DemoCrm:
    """An in-memory CRM: the first create saves, then never answers; search lags."""

    timing: Timing
    now: Callable[[], float] = time.monotonic
    records: list[_Record] = field(default_factory=list)
    creates: int = 0

    async def create(self, contact: Contact) -> str:
        """Save the contact; the first time, time out after saving."""
        self.creates += 1
        record = _Record(f"c_{len(self.records) + 1}", contact.email, self.now())
        self.records.append(record)
        if self.creates == 1:
            await asyncio.sleep(self.timing.response_timeout)
            raise TimeoutError(f"no reply after {self.timing.response_timeout:g}s")
        return record.id

    def search(self, email: str) -> list[str]:
        """What the CRM's search shows: only records older than its delay."""
        visible_from = self.now() - self.timing.search_delay
        return [
            record.id
            for record in self.records
            if record.email == email and record.saved_at <= visible_from
        ]

    def ids(self, email: str) -> list[str]:
        """Every record for this email, whether search shows it yet or not."""
        return [record.id for record in self.records if record.email == email]


def demo_ledger_path() -> Path:
    """Where the Oncer run keeps its ledger until the next run."""
    return Path(tempfile.gettempdir()) / "oncer-demo" / "oncer.db"


def _say(label: str, text: str) -> None:
    print(f"  {label:<{LABEL_WIDTH}} {text}", flush=True)


def _colour(text: str, code: str) -> str:
    # Only on a terminal, and never with NO_COLOR set (https://no-color.org).
    if not sys.stdout.isatty() or os.environ.get("NO_COLOR"):
        return text
    return f"\033[{code}m{text}\033[0m"


def _records_line(crm: DemoCrm, email: str, mode: Mode) -> None:
    ids = crm.ids(email)
    line = f"Records for {email}: {len(ids)}"
    if len(ids) > 1:
        line = f"{line} ({', '.join(ids)}) <- duplicate"
        if mode == "check-then-retry":
            line = f'{line}. "Not found" was wrong.'
        shown = _colour(line, "31")
    elif mode == "oncer":
        shown = _colour(f"It happened. {line}", "32")
    else:
        shown = _colour(line, "32")
    print(f"\n  {shown}", flush=True)


async def _create_retrying(crm: DemoCrm, contact: Contact, *, check: bool) -> None:
    try:
        await crm.create(contact)
    except TimeoutError as error:
        _say("create contact", _colour(str(error), "33"))
    if check:
        found = crm.search(contact.email)
        _say("check CRM", f"found {found[0]}" if found else "not found")
        if found:
            _say("result", f"already saved as {found[0]}")
            return
    _say("retry", f"saved as {await crm.create(contact)}")


async def _with_oncer(crm: DemoCrm, contact: Contact, ledger: Path) -> None:
    timing = crm.timing

    def find_contact(contact: Contact) -> oncer.ProbeResult:
        found = crm.search(contact.email)
        # Only the check after the timeout is shown; the one before acting finds none.
        if crm.creates:
            shown = f"found {', '.join(found)}" if found else "not found"
            _say("check CRM", shown)
        if len(found) == 1:
            return oncer.ProbeResult.found(found[0])
        if found:
            return oncer.ProbeResult.ambiguous({"matches": len(found)})
        return oncer.ProbeResult.not_found()

    store = await SqliteStore.open(ledger)
    try:

        @oncer.action(
            type="crm.create_contact",
            keys=lambda contact: {"email": contact.email},
            probe=find_contact,
            external_ref=str,
            visibility_delay=timing.search_wait,
            store=store,
        )
        async def create_contact(contact: Contact) -> str:
            try:
                return await crm.create(contact)
            except TimeoutError as error:
                _say(
                    "create contact",
                    _colour(f"{error} -> can't tell yet, not retrying", "33"),
                )
                _say(
                    "wait",
                    f"{timing.search_wait:g}s, as search lags"
                    f" {timing.search_delay:g}s behind saves",
                )
                raise

        result = await create_contact.run(contact)
    finally:
        await store.close()
    ref = f" ({result.external_ref})" if result.external_ref else ""
    _say("result", _colour(f"{result.status}{ref}", "32"))


async def run_demo(mode: Mode = "oncer", timing: Timing | None = None) -> None:
    """Run one mode and print what happened, ending with the record count."""
    crm = DemoCrm(timing or Timing())
    contact = Contact(name="Ana Souza", email="ana@example.com")
    if mode == "oncer":
        print("With Oncer: on a timeout, wait until search can see it, then check.\n")
        ledger = demo_ledger_path()
        shutil.rmtree(ledger.parent, ignore_errors=True)
        ledger.parent.mkdir(parents=True)
        await _with_oncer(crm, contact, ledger)
    elif mode == "naive":
        print("Naive retry: on a timeout, call again.\n")
        await _create_retrying(crm, contact, check=False)
    else:
        print("Check, then retry: on a timeout, search first, then call again.\n")
        await _create_retrying(crm, contact, check=True)
    _records_line(crm, contact.email, mode)
    if mode == "oncer":
        print(f"\n{TIMELINE_HINT}", flush=True)


def add_mode_arguments(parser: argparse.ArgumentParser) -> None:
    """--naive and --check-then-retry; neither means the Oncer run."""
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--naive",
        dest="mode",
        action="store_const",
        const="naive",
        help="without Oncer: on a timeout, call again",
    )
    modes.add_argument(
        "--check-then-retry",
        dest="mode",
        action="store_const",
        const="check-then-retry",
        help="without Oncer: on a timeout, search first, then call again",
    )
    parser.set_defaults(mode="oncer")


def main(argv: list[str] | None = None) -> None:
    """Run the demo."""
    parser = argparse.ArgumentParser(
        prog="python -m oncer.demo",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add_mode_arguments(parser)
    args = parser.parse_args(argv)
    asyncio.run(run_demo(args.mode))


if __name__ == "__main__":  # pragma: no cover
    main()
