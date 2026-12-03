"""Run the demo CRM and a logged-in browser for tests. Nothing leaves this machine."""

import os
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

import pytest
import uvicorn
from playwright.async_api import BrowserContext, Error, async_playwright

from apps.demo_crm import Settings, create_app


@contextmanager
def running_crm(db_path: Path) -> Iterator[str]:
    """Serve a fresh demo CRM on a free local port; yield its base URL."""
    config = uvicorn.Config(
        create_app(Settings(db_path=db_path)),
        host="127.0.0.1",
        port=0,
        log_level="warning",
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


@asynccontextmanager
async def logged_in_browser(base_url: str) -> AsyncIterator[BrowserContext]:
    """A headless Chromium context logged in to the CRM (skips without Chromium)."""
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch()
        except Error as error:
            missing = "Executable doesn't exist" in str(error)
            if missing and not os.environ.get("ONCER_REQUIRE_BROWSER"):
                pytest.skip(
                    "run `uv run playwright install chromium` for browser tests"
                )
            raise
        try:
            context = await browser.new_context(base_url=base_url)
            page = await context.new_page()
            await page.goto("/login")
            await page.fill("#username", "demo")
            await page.fill("#password", "demo")
            await page.click("button[type=submit]")
            await page.wait_for_url("**/opportunities")
            await page.close()
            yield context
        finally:
            await browser.close()
