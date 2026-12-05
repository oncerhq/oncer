"""A browser probe for the demo CRM's UI (start it: uv run python -m apps.demo_crm).

Needs `pip install 'oncer[browser]'` and `playwright install chromium`.
"""

import asyncio
import os
from urllib.parse import quote

from playwright.async_api import BrowserContext, async_playwright

import oncer
from oncer.connectors.browser import classify_browser_error, search_probe, submit_form

CRM_URL = os.environ.get("CRM_URL", "http://127.0.0.1:8100")
LOGIN = "demo"


def declare(context: BrowserContext) -> "oncer.Action[str]":
    """The guarded action, bound to one logged-in browser session."""

    async def find_opportunity(email: str, name: str) -> oncer.ProbeResult:
        return await search_probe(
            context,  # the probe opens, and closes, a tab of its own
            url=f"/opportunities?email={quote(email)}",
            rows="table.results tr.result",  # 0: not found, 1: found, 2+: ambiguous
            external_ref=lambda row: row.get_attribute("data-id"),
        )

    @oncer.action(
        type="crm.create_opportunity",
        keys=lambda email, name: {"email": email.lower(), "name": name.casefold()},
        probe=find_opportunity,
        external_ref=str,
        classify_error=classify_browser_error,
        lease_keys=lambda email, name: [f"account:{LOGIN}"],  # one form at a time
        visibility_delay=1.0,
    )
    async def create_opportunity(email: str, name: str) -> str:
        page = await context.new_page()
        try:
            return await submit_form(
                page,
                url="/opportunities/new",
                fields={"#name": name, "#email": email},
                submit="button[type=submit]",
                confirmed="#saved-id",  # shown once the save went through
                rejected=".form-error",  # shown when the form was refused
                step_timeout=2.0,  # seconds for each step, the save included
            )
        finally:
            await page.close()

    return create_opportunity


async def main() -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(base_url=CRM_URL)
        page = await context.new_page()
        await page.goto("/login")
        await page.fill("#username", LOGIN)
        await page.fill("#password", "demo")
        await page.click("button[type=submit]")
        await page.wait_for_url("**/opportunities")
        await page.close()

        # For the next save only, the demo CRM saves, then never answers.
        faults = {"drop_response": True, "times": 1}
        await context.request.post("/_admin/faults", data=faults)

        create_opportunity = declare(context)
        result = await create_opportunity.run("bo@example.com", "Annual renewal")
        print(result.status, result.external_ref)  # COMMITTED, and the new ID
        await browser.close()


asyncio.run(main())
