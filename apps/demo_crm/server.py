"""Serve the demo CRM in a background thread, for tests and the benchmark."""

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import uvicorn

from apps.demo_crm.app import Settings, create_app


@contextmanager
def running_crm(db_path: Path, *, log_level: str = "warning") -> Iterator[str]:
    """Serve a fresh demo CRM on a free local port; yield its base URL."""
    config = uvicorn.Config(
        create_app(Settings(db_path=db_path)),
        host="127.0.0.1",
        port=0,
        log_level=log_level,
        # Requests held by "drop" faults are cancelled instead of awaited at exit.
        timeout_graceful_shutdown=1,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("the demo CRM did not start")
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
