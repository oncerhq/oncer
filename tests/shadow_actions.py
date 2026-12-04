"""Shadow-mode actions that `shadow-report --import shadow_actions` finds.

An in-memory CRM (the CLI runs in the same process in tests), so nothing leaves it.
"""

from pydantic import BaseModel

import oncer

RECORDS: list[str] = []
DROP: set[str] = set()
"""Emails whose next save goes through but whose response is lost."""
LOSE: set[str] = set()
"""Emails whose next request is lost before anything is saved."""


class Contact(BaseModel):
    email: str
    phone: str = ""


def reset() -> None:
    RECORDS.clear()
    DROP.clear()
    LOSE.clear()


def find_contact(contact: Contact) -> oncer.ProbeResult:
    matches = RECORDS.count(contact.email)
    if matches == 0:
        return oncer.ProbeResult.not_found()
    if matches == 1:
        return oncer.ProbeResult.found(f"c_{contact.email}")
    return oncer.ProbeResult.ambiguous({"matches": matches})


def broken_probe(contact: Contact) -> oncer.ProbeResult:
    raise ConnectionError("search service down")


async def _save(contact: Contact) -> str:
    if contact.email in LOSE:
        LOSE.discard(contact.email)
        raise TimeoutError("no response")
    RECORDS.append(contact.email)
    if contact.email in DROP:
        DROP.discard(contact.email)
        raise TimeoutError("no response")
    return f"c_{contact.email}"


create_contact = oncer.wrap(
    _save,
    type="test.shadow.create_contact",
    keys=lambda contact: {"email": contact.email},
    probe=find_contact,
    store_payload=True,
    mode="shadow",
)

with_phone = oncer.wrap(
    _save,
    type="test.shadow.with_phone",
    keys=lambda contact: {"email": contact.email},
    probe=find_contact,
    sensitive_fields=["phone"],
    store_payload=True,
    mode="shadow",
)

no_probe = oncer.wrap(
    _save,
    type="test.shadow.no_probe",
    keys=lambda contact: {"email": contact.email},
    store_payload=True,
    mode="shadow",
)

no_payload = oncer.wrap(
    _save,
    type="test.shadow.no_payload",
    keys=lambda contact: {"email": contact.email},
    probe=find_contact,
    mode="shadow",
)

flaky_probe = oncer.wrap(
    _save,
    type="test.shadow.flaky_probe",
    keys=lambda contact: {"email": contact.email},
    probe=broken_probe,
    store_payload=True,
    mode="shadow",
)
