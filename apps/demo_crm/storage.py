"""The demo CRM's opportunities, in one SQLite file."""

import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Opportunity:
    """One stored opportunity."""

    id: int
    name: str
    email: str
    phone: str
    notes: str
    created_at: float


class Storage:
    """Thread-safe access to the opportunities table (no uniqueness, on purpose)."""

    def __init__(self, path: Path) -> None:
        self._connection = sqlite3.connect(path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock, self._connection:
            self._connection.execute(
                "CREATE TABLE IF NOT EXISTS opportunities ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,"
                " email TEXT NOT NULL, phone TEXT NOT NULL, notes TEXT NOT NULL,"
                " created_at REAL NOT NULL)"
            )

    def create(self, name: str, email: str, phone: str, notes: str) -> int:
        """Store an opportunity and return its ID."""
        with self._lock, self._connection:
            cursor = self._connection.execute(
                "INSERT INTO opportunities (name, email, phone, notes, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (name, email, phone, notes, time.time()),
            )
        return int(cursor.lastrowid or 0)

    def search(self, email: str, visible_after: float = 0.0) -> list[Opportunity]:
        """Opportunities for `email` saved at least `visible_after` seconds ago."""
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM opportunities WHERE email = ? AND created_at <= ?"
                " ORDER BY id",
                (email, time.time() - visible_after),
            ).fetchall()
        return [Opportunity(**row) for row in rows]

    def email_taken(self, email: str) -> bool:
        """True if any opportunity, visible yet or not, uses `email`."""
        with self._lock:
            row = self._connection.execute(
                "SELECT 1 FROM opportunities WHERE email = ?", (email,)
            ).fetchone()
        return row is not None

    def reset(self) -> None:
        """Delete every opportunity."""
        with self._lock, self._connection:
            self._connection.execute("DELETE FROM opportunities")

    def close(self) -> None:
        """Close the database."""
        self._connection.close()
