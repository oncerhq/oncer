"""A small upstream MCP server for proxy tests, with fault switches.

State lives in one SQLite file, so a test can read the truth (what was really
written) whether the server runs in-process or as a subprocess:

    python tests/mcp_fake_upstream.py STATE_DB

Faults are queued per tool in the `faults` table and used up one per call:
`error_before_write`, `uncertain_error` (writes, then answers "timed out"),
`uncertain_no_write` (answers "timed out" without writing),
`drop_after_write` (writes, then never answers), `delay:<seconds>` (answers late,
then writes). `visibility_delay` (seconds) hides new records from search.
"""

import asyncio
import json
import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict

HANG_SECONDS = 3600.0


class Record(BaseModel):
    id: str
    email: str
    name: str


class StrictRecord(Record):
    """A result shape that allows no extra fields."""

    model_config = ConfigDict(extra="forbid")


class SearchResult(BaseModel):
    results: list[Record]


class FakeState:
    """The fake system's records, call log and fault switches, in one file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        with self._db() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS records (
                    id TEXT PRIMARY KEY, email TEXT, name TEXT,
                    idempotency_key TEXT, created REAL);
                CREATE TABLE IF NOT EXISTS calls (
                    n INTEGER PRIMARY KEY AUTOINCREMENT, tool TEXT,
                    arguments TEXT, meta TEXT);
                CREATE TABLE IF NOT EXISTS faults (
                    n INTEGER PRIMARY KEY AUTOINCREMENT, tool TEXT, fault TEXT);
                CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value REAL);
                """
            )

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        # `with connection:` alone never closes it (Python 3.13+ warns).
        with closing(
            sqlite3.connect(self.path, isolation_level=None, timeout=10)
        ) as db:
            yield db

    def queue(self, tool: str, *faults: str | None) -> None:
        """Faults for the next calls of `tool`, in order (None = no fault)."""
        with self._db() as db:
            db.executemany(
                "INSERT INTO faults (tool, fault) VALUES (?, ?)",
                [(tool, fault or "") for fault in faults],
            )

    def set_visibility_delay(self, seconds: float) -> None:
        with self._db() as db:
            db.execute(
                "INSERT OR REPLACE INTO settings VALUES ('visibility_delay', ?)",
                (seconds,),
            )

    def next_fault(self, tool: str) -> str:
        with self._db() as db:
            row = db.execute(
                "SELECT n, fault FROM faults WHERE tool = ? ORDER BY n LIMIT 1", (tool,)
            ).fetchone()
            if row is None:
                return ""
            db.execute("DELETE FROM faults WHERE n = ?", (row[0],))
            return str(row[1])

    def log_call(self, tool: str, arguments: dict[str, object], meta: object) -> None:
        with self._db() as db:
            db.execute(
                "INSERT INTO calls (tool, arguments, meta) VALUES (?, ?, ?)",
                (tool, json.dumps(arguments), json.dumps(meta)),
            )

    def calls(self, tool: str) -> list[dict[str, object]]:
        """Every call of `tool` that reached the server, oldest first."""
        with self._db() as db:
            rows = db.execute(
                "SELECT arguments, meta FROM calls WHERE tool = ? ORDER BY n", (tool,)
            ).fetchall()
        return [{"arguments": json.loads(a), "meta": json.loads(m)} for a, m in rows]

    def records(self, email: str | None = None) -> list[Record]:
        """The truth: every record, visible to search or not."""
        query = "SELECT id, email, name FROM records"
        params: tuple[object, ...] = ()
        if email is not None:
            query += " WHERE email = ?"
            params = (email,)
        with self._db() as db:
            rows = db.execute(query + " ORDER BY rowid", params).fetchall()
        return [Record(id=i, email=e, name=n) for i, e, n in rows]

    def write(self, email: str, name: str, idempotency_key: str | None) -> Record:
        with self._db() as db:
            if idempotency_key:
                existing = db.execute(
                    "SELECT id, email, name FROM records WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing is not None:
                    return Record(id=existing[0], email=existing[1], name=existing[2])
            count = db.execute("SELECT count(*) FROM records").fetchone()[0]
            record = Record(id=f"r_{count + 1}", email=email, name=name)
            db.execute(
                "INSERT INTO records VALUES (?, ?, ?, ?, ?)",
                (record.id, email, name, idempotency_key, time.time()),
            )
        return record

    def search(self, email: str) -> list[Record]:
        with self._db() as db:
            setting = db.execute(
                "SELECT value FROM settings WHERE name = 'visibility_delay'"
            ).fetchone()
            delay = float(setting[0]) if setting else 0.0
            rows = db.execute(
                "SELECT id, email, name FROM records WHERE email = ? AND created <= ?"
                " ORDER BY rowid",
                (email, time.time() - delay),
            ).fetchall()
        return [Record(id=i, email=e, name=n) for i, e, n in rows]


def build_server(state: FakeState) -> MCPServer:
    """The fake upstream: a write tool, its search, a plain read, a resource, a
    prompt and a tool that reports progress."""
    server = MCPServer("fake-crm", instructions="A fake CRM for Oncer's tests.")

    @server.tool(description="Create a record. Not idempotent.")
    async def create_record(
        email: str, name: str, ctx: Context, idempotency_key: str | None = None
    ) -> Record:
        arguments: dict[str, object] = {"email": email, "name": name}
        if idempotency_key is not None:
            arguments["idempotency_key"] = idempotency_key
        state.log_call("create_record", arguments, ctx.request_context.meta)
        fault = state.next_fault("create_record")
        if fault == "error_before_write":
            raise ToolError("name is not valid: must not be empty")
        if fault == "uncertain_no_write":
            raise ToolError("the CRM timed out after 30s")
        if fault.startswith("delay:"):
            await asyncio.sleep(float(fault.removeprefix("delay:")))
        record = state.write(email, name, idempotency_key)
        if fault == "uncertain_error":
            raise ToolError("the CRM timed out after 30s")
        if fault == "drop_after_write":
            await asyncio.sleep(HANG_SECONDS)
        return record

    @server.tool(description="Add a note. Not idempotent.", structured_output=False)
    async def add_note(email: str, text: str) -> str:
        state.log_call("add_note", {"email": email, "text": text}, None)
        state.write(email, f"note: {text}", None)
        return f"Added a note for {email}."

    @server.tool(description="Find records by email.")
    async def search_records(email: str) -> SearchResult:
        state.log_call("search_records", {"email": email}, None)
        fault = state.next_fault("search_records")
        if fault == "error_before_write":
            raise ToolError("search is down")
        return SearchResult(results=state.search(email))

    @server.tool(description="Create a record; its result allows no extra fields.")
    async def create_strict_record(email: str, name: str) -> StrictRecord:
        state.log_call("create_strict_record", {"email": email, "name": name}, None)
        record = state.write(email, name, None)
        return StrictRecord(id=record.id, email=record.email, name=record.name)

    @server.tool(description="Find record IDs by email (no names).")
    async def search_record_ids(email: str) -> dict[str, list[dict[str, str]]]:
        found = state.search(email)
        return {"results": [{"id": r.id, "email": r.email} for r in found]}

    @server.tool(description="Read one record.")
    async def get_record(record_id: str) -> Record:
        for record in state.records():
            if record.id == record_id:
                return record
        raise ToolError(f"no record {record_id}")

    @server.tool(description="Count slowly, reporting progress.")
    async def count_to(n: int, ctx: Context) -> str:
        for i in range(1, n + 1):
            await ctx.report_progress(i, n, f"counted {i}")
        return f"counted to {n}"

    @server.tool(description="Echo one HTTP request header (Streamable HTTP only).")
    async def echo_header(name: str, ctx: Context) -> str:
        return (ctx.headers or {}).get(name.lower(), "")

    @server.tool(description="Say the tool list changed (it didn't).")
    async def announce_tools_changed(ctx: Context) -> str:
        await ctx.notify_tools_changed()
        return "announced"

    @server.resource("records://all", description="Every record, as JSON.")
    def all_records() -> str:
        return json.dumps([r.model_dump() for r in state.records()])

    @server.prompt(description="Ask for a record summary.")
    def summarise(record_id: str) -> str:
        return f"Summarise record {record_id} in one line."

    return server


if __name__ == "__main__":
    build_server(FakeState(Path(sys.argv[1]))).run("stdio")
