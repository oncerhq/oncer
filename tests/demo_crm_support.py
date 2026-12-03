"""A logged-in browser for tests against the demo CRM. Nothing leaves this machine."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from playwright.async_api import BrowserContext, Error, async_playwright


@asynccontextmanager
async def logged_in_browser(base_url: str) -> AsyncIterator[BrowserContext]:
    """A headless Chromium context logged in to the CRM (skips without Chromium)."""
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch()
        except Error as error:
            skip_if_chromium_missing(error)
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


def skip_if_chromium_missing(error: Error) -> None:
    """Skip the test if `error` means Chromium isn't installed (unless CI needs it)."""
    missing = "Executable doesn't exist" in str(error)
    if missing and not os.environ.get("ONCER_REQUIRE_BROWSER"):
        pytest.skip("run `uv run playwright install chromium` for browser tests")
