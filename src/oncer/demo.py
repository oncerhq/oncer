"""See Oncer work in under a minute: `python -m oncer.demo`.

A fake in-memory CRM saves a contact, then drops the response, like a timeout after
the write went through. First a plain retry loop creates a duplicate; then the same
call wrapped by Oncer ends COMMITTED with exactly one record. Nothing leaves this
process, and the ledger is a temporary file deleted at the end.
"""

import argparse
import asyncio
import shutil
import tempfile
import time
from pathlib import Path

from pydantic import BaseModel

import oncer
from oncer.core.timeline import format_timeline
from oncer.store import SqliteStore

# Kept short for the demo; the real default (5s) suits real systems' search lag.
VISIBILITY_DELAY = 2.0
PAUSE_SECONDS = 1.0


class Contact(BaseModel):
    """What the agent wants to create."""

    name: str
    email: str


class FlakyCrm:
    """An in-memory CRM whose first create saves the record, then never answers."""

    def __init__(self) -> None:
        self.records: list[dict[str, str]] = []
        self.calls = 0

    async def create_contact(self, contact: Contact) -> str:
        """Save the contact; the first time, "lose" the response."""
        self.calls += 1
        contact_id = f"c_{len(self.records) + 1}"
        self.records.append({"id": contact_id, **contact.model_dump()})
        if self.calls == 1:
            raise TimeoutError("saved, but the response never arrived")
        return contact_id

    def find(self, email: str) -> list[dict[str, str]]:
        """Search by email, the way a probe would."""
        return [record for record in self.records if record["email"] == email]


class Demo:
    """Prints the story, step by step."""

    def __init__(self, pause: float) -> None:
        self._pause = pause

    def say(self, text: str = "") -> None:
        print(text, flush=True)

    def step(self, title: str) -> None:
        time.sleep(self._pause)
        self.say()
        self.say(title)
        self.say("-" * len(title))


async def naive_retry(demo: Demo, contact: Contact) -> None:
    """The usual loop: on a timeout, call again."""
    crm = FlakyCrm()
    demo.step("1. Without Oncer: the usual retry loop")
    for attempt in (1, 2):
        try:
            contact_id = await crm.create_contact(contact)
        except TimeoutError as error:
            demo.say(f"   attempt {attempt}: timed out ({error}); retrying")
            continue
        demo.say(f"   attempt {attempt}: ok, created {contact_id}")
        break
    found = crm.find(contact.email)
    demo.say(f"   Contacts for {contact.email} in the CRM: {len(found)}   <- duplicate")


async def with_oncer(demo: Demo, contact: Contact, store: SqliteStore) -> None:
    """The same call, guarded: UNKNOWN, then a probe, then COMMITTED."""
    crm = FlakyCrm()

    def find_contact(contact: Contact) -> oncer.ProbeResult:
        matches = crm.find(contact.email)
        demo.say(
            f"   probe: searched the CRM for {contact.email}: {len(matches)} found"
        )
        if len(matches) == 1:
            return oncer.ProbeResult.found(matches[0]["id"])
        if matches:
            return oncer.ProbeResult.ambiguous({"matches": len(matches)})
        return oncer.ProbeResult.not_found()

    @oncer.action(
        type="crm.create_contact",
        keys=lambda contact: {"email": contact.email},
        probe=find_contact,
        external_ref=str,
        visibility_delay=VISIBILITY_DELAY,
        store=store,
    )
    async def create_contact(contact: Contact) -> str:
        demo.say("   calling the CRM...")
        try:
            return await crm.create_contact(contact)
        except TimeoutError as error:
            demo.say(f"   timed out ({error}): Oncer marks the action UNKNOWN")
            demo.say(
                f"   waiting {VISIBILITY_DELAY:.0f}s for the CRM's search to catch up,"
                " then probing instead of retrying"
            )
            raise

    demo.step("2. With Oncer: the same call, guarded")
    demo.say("   Oncer records the intent in its ledger and checks the CRM first:")
    result = await create_contact.run(contact)
    found = crm.find(contact.email)
    demo.say(f"   Result: {result.status} (external ref {result.external_ref})")
    demo.say(f'   The agent is told: "{result.agent_message}"')
    demo.say(f"   Contacts for {contact.email} in the CRM: {len(found)}")
    demo.say()
    demo.say(f"   Timeline of {result.action_id}:")
    for line in format_timeline(await store.events(result.action_id)):
        demo.say(f"     {line}")

    demo.step("3. The agent calls the tool again (agents often do)")
    calls_before = crm.calls
    again = await create_contact.run(contact)
    demo.say(
        f"   Result: {again.status}, from the ledger; CRM calls made:"
        f" {crm.calls - calls_before}"
    )
    demo.say(
        f"   Contacts for {contact.email} in the CRM: {len(crm.find(contact.email))}"
    )


async def run_demo(pause: float = PAUSE_SECONDS) -> None:
    """The whole demo, with a throwaway ledger."""
    demo = Demo(pause)
    contact = Contact(name="Ana Souza", email="ana@example.com")
    demo.say("Oncer demo: creating one contact in a CRM that saves, then times out.")
    await naive_retry(demo, contact)
    folder = Path(tempfile.mkdtemp(prefix="oncer-demo-"))
    store = await SqliteStore.open(folder / "ledger.db")
    try:
        await with_oncer(demo, contact, store)
    finally:
        await store.close()
        shutil.rmtree(folder, ignore_errors=True)
    demo.step("That's it")
    demo.say("   In your own code, no configure() call is needed: Oncer creates")
    demo.say(
        "   ./oncer.db on first use and logs where. In production, set ONCER_STORE"
    )
    demo.say(
        "   to one fixed path or a Postgres URL, so every process shares a ledger."
    )


def main(argv: list[str] | None = None) -> None:
    """Run the demo."""
    parser = argparse.ArgumentParser(prog="python -m oncer.demo", description=__doc__)
    parser.add_argument(
        "--no-pause", action="store_true", help="don't pause between steps"
    )
    args = parser.parse_args(argv)
    asyncio.run(run_demo(0.0 if args.no_pause else PAUSE_SECONDS))


if __name__ == "__main__":  # pragma: no cover
    main()
