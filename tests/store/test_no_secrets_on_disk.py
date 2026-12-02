from pathlib import Path

from oncer.core.ledger import apply_trigger, record_intent
from oncer.core.models import ActionPatch, EventType, Mode, NewEvent
from oncer.core.redact import redact, redact_text
from oncer.core.status import Status, Trigger
from oncer.store import SqliteStore

# Fake values only. Each must never appear in any file SQLite writes.
SECRETS = [
    "hunter2-password",
    "+55 11 99999-0000",
    "sk_live_51HxSecretStripeKey",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJzZWNyZXQifQ.c2lnbmF0dXJl",
    "session-cookie-value-123",
    "private-notes-about-carlos",
]
VISIBLE_MARKER = "visible-marker-carlos"


def database_bytes(db_path: Path) -> bytes:
    files = [db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")]
    return b"".join(path.read_bytes() for path in files if path.exists())


async def write_everything(store: SqliteStore) -> None:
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


async def test_no_secret_reaches_the_database_files(db_path: Path) -> None:
    async with await SqliteStore.open(db_path) as store:
        await write_everything(store)
        on_disk_while_open = database_bytes(db_path)
    on_disk_after_close = database_bytes(db_path)

    for snapshot in (on_disk_while_open, on_disk_after_close):
        # Control: the files really contain the data we wrote.
        assert VISIBLE_MARKER.encode() in snapshot
        for secret in SECRETS:
            assert secret.encode() not in snapshot, secret
