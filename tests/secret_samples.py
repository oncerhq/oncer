"""Fake secrets written through a store, to prove none of them is ever stored."""

from oncer.core.ledger import apply_trigger, record_intent
from oncer.core.models import ActionPatch, EventType, Mode, NewEvent
from oncer.core.redact import redact, redact_text
from oncer.core.status import Status, Trigger
from oncer.store.base import LedgerStore

# Fake values only. None may ever appear in what a store writes.
SECRETS = [
    "hunter2-password",
    "+55 11 99999-0000",
    "sk_live_51HxSecretStripeKey",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJzZWNyZXQifQ.c2lnbmF0dXJl",
    "session-cookie-value-123",
    "private-notes-about-carlos",
]
VISIBLE_MARKER = "visible-marker-carlos"


async def write_everything(store: LedgerStore) -> None:
    sensitive = ["phone", "notes"]
    payload = {
        "name": VISIBLE_MARKER,
        "phone": SECRETS[1],
        "notes": SECRETS[5],
        "auth": {"password": SECRETS[0], "api_key": SECRETS[2]},
    }
    row = await record_intent(
        store,
        action_type="crm.create_contact",
        connector="crm",
        keys={"phone": SECRETS[1]},
        payload=payload,
        mode=Mode.ENFORCE,
        sensitive_fields=sensitive,
        store_payload=True,
    )
    await apply_trigger(store, row.action_id, Status.PENDING, Trigger.EXECUTE_STARTED)
    await apply_trigger(
        store,
        row.action_id,
        Status.IN_FLIGHT,
        Trigger.RESPONSE_UNCLEAR,
        ActionPatch(
            evidence=redact(
                {"headers": {"Set-Cookie": SECRETS[4]}, "body": payload}, sensitive
            ),
            last_error=redact_text(f"401 for Bearer {SECRETS[3]}"),
        ),
    )
    await store.append_event(
        NewEvent(
            action_id=row.action_id,
            type=EventType.PROBE_RUN,
            data=redact(
                {"query": {"phone": SECRETS[1]}, "token": SECRETS[2]}, sensitive
            ),
        )
    )
