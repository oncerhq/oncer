from pathlib import Path

from secret_samples import SECRETS, VISIBLE_MARKER, write_everything

from oncer.store import SqliteStore


def database_bytes(db_path: Path) -> bytes:
    files = [db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")]
    return b"".join(path.read_bytes() for path in files if path.exists())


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
