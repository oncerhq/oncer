"""How a runner talks to the demo CRM: over its JSON API, or through its UI."""

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from typing import Protocol
from urllib.parse import quote, urlencode

import httpx
from playwright.async_api import Browser, BrowserContext, async_playwright
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from apps.bench.plan import planned_timeout
from apps.demo_crm.client import (
    NewOpportunity,
    classify_api_error,
    create_opportunity,
    find_opportunity,
)
from oncer import DefinitiveFailure, ProbeResult
from oncer.connectors.browser import (
    SubmitOutcomeUnknown,
    classify_browser_error,
    search_probe,
    submit_form,
)
from oncer.core.failures import ErrorClass

API_RESPONSE_TIMEOUT = 0.5
BROWSER_RESPONSE_TIMEOUT = 2.0
PATIENT_TIMEOUT = 5.0
"""The client timeout where a scenario injects no timing fault: a slow machine
must not turn into a timeout nobody chose."""


class Driver(Protocol):
    """Creates opportunities and probes for them, one way or another."""

    name: str
    response_timeout: float
    """The short client timeout, in seconds, for calls meant to time out; fault
    delays are multiples of it."""
    call_errors: tuple[type[BaseException], ...]
    """Errors a failed create raises; anything else is a bug in the benchmark."""
    timeouts: Counter[str]
    """Unplanned timeouts (calls not meant to time out), by email, since the
    counter was last cleared."""

    def use_timeout(self, seconds: float) -> None:
        """How long calls not meant to time out wait for the CRM from now on."""
        ...

    async def create(
        self, opportunity: NewOpportunity, faults: Mapping[str, str]
    ) -> str:
        """Create the opportunity with these faults; return the CRM's ID for it."""
        ...

    async def find(self, email: str) -> ProbeResult:
        """Probe: how many opportunities with this email can be seen."""
        ...

    def classify(self, error: BaseException) -> ErrorClass | None:
        """For Oncer's `classify_error=`."""
        ...

    def worth_retrying(self, error: BaseException) -> bool:
        """What the usual retry loop retries: timeouts, lost connections, 5xx."""
        ...


class ApiDriver:
    """The JSON API, with plain httpx."""

    name = "api"
    call_errors: tuple[type[BaseException], ...] = (httpx.HTTPError,)

    def __init__(
        self, base_url: str, response_timeout: float = API_RESPONSE_TIMEOUT
    ) -> None:
        self.response_timeout = response_timeout
        self.timeouts: Counter[str] = Counter()
        # Held "dropped" requests keep their connection until they time out.
        limits = httpx.Limits(max_connections=None, max_keepalive_connections=50)
        self._http = httpx.AsyncClient(
            base_url=base_url, timeout=PATIENT_TIMEOUT, limits=limits
        )
        self._short = httpx.AsyncClient(
            base_url=base_url, timeout=response_timeout, limits=limits
        )

    def use_timeout(self, seconds: float) -> None:
        self._http.timeout = httpx.Timeout(seconds)

    async def create(
        self, opportunity: NewOpportunity, faults: Mapping[str, str]
    ) -> str:
        if planned_timeout(faults):
            return str(await create_opportunity(self._short, opportunity, faults))
        with self._counting_timeouts(opportunity.email):
            return str(await create_opportunity(self._http, opportunity, faults))

    async def find(self, email: str) -> ProbeResult:
        with self._counting_timeouts(email):
            return await find_opportunity(self._http, email)

    @contextmanager
    def _counting_timeouts(self, email: str) -> Iterator[None]:
        try:
            yield
        except httpx.TimeoutException:
            self.timeouts[email] += 1
            raise

    def classify(self, error: BaseException) -> ErrorClass | None:
        return classify_api_error(error)

    def worth_retrying(self, error: BaseException) -> bool:
        if isinstance(error, httpx.HTTPStatusError):
            return error.response.status_code >= 500
        return isinstance(error, httpx.TransportError)

    async def close(self) -> None:
        await self._http.aclose()
        await self._short.aclose()


@asynccontextmanager
async def api_driver(
    base_url: str, response_timeout: float = API_RESPONSE_TIMEOUT
) -> AsyncIterator[ApiDriver]:
    """An API driver, closed on exit."""
    driver = ApiDriver(base_url, response_timeout)
    try:
        yield driver
    finally:
        await driver.close()


async def count_records(http: httpx.AsyncClient, email: str) -> int:
    """The truth: how many records exist for `email`, ignoring any visibility delay."""
    response = await http.get(
        "/api/opportunities", params={"email": email, "visibility_delay": "0"}
    )
    response.raise_for_status()
    return len(response.json())


async def set_visibility_delay(http: httpx.AsyncClient, seconds: float) -> None:
    """Make new records show up in search only after `seconds`."""
    response = await http.post("/_admin/faults", json={"visibility_delay": seconds})
    response.raise_for_status()


class BrowserDriver:
    """The UI, with Playwright: a pool of logged-in sessions, one tab per call."""

    name = "browser"

    def __init__(
        self,
        contexts: list[BrowserContext],
        response_timeout: float = BROWSER_RESPONSE_TIMEOUT,
    ) -> None:
        self.response_timeout = response_timeout
        self.timeouts: Counter[str] = Counter()
        self._call_timeout = PATIENT_TIMEOUT
        self.call_errors: tuple[type[BaseException], ...] = (
            DefinitiveFailure,
            SubmitOutcomeUnknown,
            PlaywrightError,
        )
        self._sessions: asyncio.Queue[BrowserContext] = asyncio.Queue()
        for context in contexts:
            self._sessions.put_nowait(context)

    def use_timeout(self, seconds: float) -> None:
        self._call_timeout = seconds

    @contextmanager
    def _counting_timeouts(
        self, email: str, *, planned: bool = False
    ) -> Iterator[None]:
        try:
            yield
        except (SubmitOutcomeUnknown, PlaywrightTimeoutError):
            # SubmitOutcomeUnknown: no confirmation appeared within the timeout.
            if not planned:
                self.timeouts[email] += 1
            raise

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[BrowserContext]:
        context = await self._sessions.get()
        try:
            yield context
        finally:
            self._sessions.put_nowait(context)

    async def create(
        self, opportunity: NewOpportunity, faults: Mapping[str, str]
    ) -> str:
        query = f"?{urlencode(faults)}" if faults else ""
        planned = planned_timeout(faults)
        async with self._session() as context:
            page = await context.new_page()
            try:
                with self._counting_timeouts(opportunity.email, planned=planned):
                    return await submit_form(
                        page,
                        url=f"/opportunities/new{query}",
                        fields={
                            "#name": opportunity.name,
                            "#email": opportunity.email,
                            "#phone": opportunity.phone,
                        },
                        submit="button[type=submit]",
                        confirmed="#saved-id",
                        rejected=".form-error",
                        step_timeout=(
                            self.response_timeout if planned else self._call_timeout
                        ),
                    )
            finally:
                await page.close()

    async def find(self, email: str) -> ProbeResult:
        async with self._session() as context:
            with self._counting_timeouts(email):
                return await search_probe(
                    context,
                    url=f"/opportunities?email={quote(email)}",
                    rows="table.results tr.result",
                    ready="table.results",
                    external_ref=lambda row: row.get_attribute("data-id"),
                    step_timeout=self._call_timeout,
                )

    def classify(self, error: BaseException) -> ErrorClass | None:
        return classify_browser_error(error)

    def worth_retrying(self, error: BaseException) -> bool:
        return isinstance(error, SubmitOutcomeUnknown | PlaywrightError)


async def log_in(browser: Browser, base_url: str) -> BrowserContext:
    """A new browser session, logged in to the demo CRM as demo/demo."""
    context = await browser.new_context(base_url=base_url)
    page = await context.new_page()
    await page.goto("/login")
    await page.fill("#username", "demo")
    await page.fill("#password", "demo")
    await page.click("button[type=submit]")
    await page.wait_for_url("**/opportunities")
    await page.close()
    return context


@asynccontextmanager
async def browser_driver(
    base_url: str,
    sessions: int,
    response_timeout: float = BROWSER_RESPONSE_TIMEOUT,
) -> AsyncIterator[BrowserDriver]:
    """A browser driver with `sessions` logged-in sessions in one headless Chromium."""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            contexts = [await log_in(browser, base_url) for _ in range(sessions)]
            yield BrowserDriver(contexts, response_timeout)
        finally:
            await browser.close()
