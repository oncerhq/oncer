"""Browser connector (`oncer[browser]`): submit a form, and probe by searching the UI.

Use one logged-in browser context per account, and declare
`lease_keys=lambda ...: [f"account:{login}"]` so two runs never drive one session.
"""

import logging
from collections.abc import Awaitable, Callable, Mapping

from oncer.core.errors import OncerError
from oncer.core.failures import DefinitiveFailure, ErrorClass
from oncer.core.results import ProbeResult
from oncer.core.spec import resolve

try:
    from playwright.async_api import BrowserContext, Locator, Page
    from playwright.async_api import Error as PlaywrightError
except ImportError as error:  # pragma: no cover - only without the extra
    raise ImportError(
        "the browser connector needs Playwright: pip install 'oncer[browser]'"
    ) from error

logger = logging.getLogger("oncer")

ExternalRefReader = Callable[[Locator], str | None | Awaitable[str | None]]
"""Reads the external ID from the matching row; may be async, like get_attribute."""


class SubmitOutcomeUnknown(OncerError):
    """The submit was attempted, but whether the system saved it can't be seen."""


async def submit_form(
    page: Page,
    *,
    url: str,
    fields: Mapping[str, str],
    submit: str,
    confirmed: str,
    rejected: str | None = None,
    step_timeout: float = 30.0,
) -> str:
    """Fill and submit a form; return the text of the `confirmed` element.

    Raises DefinitiveFailure if the form couldn't be submitted or the page shows
    `rejected`, and SubmitOutcomeUnknown (an UNKNOWN outcome) if anything goes
    wrong from the moment the submit click is attempted. `step_timeout` is how long
    each step (load, fill, click, waiting for the outcome) may take, in seconds.
    """
    milliseconds = step_timeout * 1000
    try:
        await page.goto(url, timeout=milliseconds)
        for selector, value in fields.items():
            await page.fill(selector, value, timeout=milliseconds)
        button = page.locator(submit)
        await button.wait_for(state="visible", timeout=milliseconds)
    except Exception as error:
        # Nothing was submitted, so nothing can have happened in the system.
        raise DefinitiveFailure(
            f"could not submit the form ({type(error).__name__})"
        ) from error

    # From here the system may have received the submit, even if the click raises.
    logger.debug("oncer: clicking submit on %s", page.url)
    outcome = page.locator(confirmed)
    if rejected is not None:
        outcome = outcome.or_(page.locator(rejected))
    try:
        await button.click(timeout=milliseconds)
        await outcome.first.wait_for(state="visible", timeout=milliseconds)
        # Confirmation wins: if it shows, the save happened, whatever else is shown.
        if await page.locator(confirmed).count():
            return (await page.locator(confirmed).first.inner_text()).strip()
        reason = (await page.locator(str(rejected)).first.inner_text()).strip()
    except Exception as error:
        raise SubmitOutcomeUnknown(
            f"submitted, but the outcome is unknown ({type(error).__name__})"
        ) from error
    raise DefinitiveFailure(reason or "the form was rejected")


async def search_probe(
    context: BrowserContext,
    *,
    url: str,
    rows: str,
    ready: str | None = None,
    external_ref: ExternalRefReader | None = None,
    step_timeout: float = 30.0,
) -> ProbeResult:
    """Probe by opening a search page in a fresh tab and counting matching rows.

    0 rows is not_found, 1 is found, 2 or more is ambiguous. The probe never reuses
    the action's page: after a timeout that page may be mid-navigation.
    `ready` is a selector to wait for before counting (for pages that render late);
    `step_timeout` is how long loading and waiting may each take, in seconds.
    """
    milliseconds = step_timeout * 1000
    page = await context.new_page()
    try:
        await page.goto(url, timeout=milliseconds)
        if ready is not None:
            await page.locator(ready).first.wait_for(timeout=milliseconds)
        matches = page.locator(rows)
        count = await matches.count()
        if count == 0:
            return ProbeResult.not_found(evidence={"matches": 0})
        if count > 1:
            return ProbeResult.ambiguous(evidence={"matches": count})
        ref = None if external_ref is None else await resolve(external_ref(matches))
        return ProbeResult.found(external_ref=ref, evidence={"matches": 1})
    finally:
        await page.close()


def classify_browser_error(error: BaseException) -> ErrorClass | None:
    """For `classify_error=`: browser errors after a submit are ambiguous."""
    if isinstance(error, SubmitOutcomeUnknown | PlaywrightError):
        return "ambiguous"
    return None
