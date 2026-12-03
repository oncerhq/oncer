"""Acceptance: the browser connector against the demo CRM's UI, in real Chromium."""

import asyncio
from collections.abc import AsyncIterator
from urllib.parse import quote

import httpx
import pytest
from playwright.async_api import BrowserContext, Locator
from playwright.async_api import Error as PlaywrightError

import oncer
from apps.demo_crm.client import NewOpportunity
from oncer.connectors.browser import (
    SubmitOutcomeUnknown,
    classify_browser_error,
    search_probe,
    submit_form,
)
from oncer.store import SqliteStore

CARLOS = NewOpportunity(name="Carlos", email="carlos@example.com")
STEP_TIMEOUT = 1.0
RESULT_ROWS = "table.results tr.result"


@pytest.fixture
async def http(crm: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(base_url=crm, timeout=5) as client:
        yield client


async def set_faults(http: httpx.AsyncClient, **faults: object) -> None:
    (await http.post("/_admin/faults", json=faults)).raise_for_status()


async def saved(http: httpx.AsyncClient) -> int:
    await set_faults(http)  # nothing hidden by a visibility delay
    found = await http.get("/api/opportunities", params={"email": CARLOS.email})
    return len(found.json())


async def submit(
    context: BrowserContext, opportunity: NewOpportunity, **overrides: str
) -> str:
    page = await context.new_page()
    try:
        options = {
            "url": "/opportunities/new",
            "fields": {"#name": opportunity.name, "#email": opportunity.email},
            "submit": "button[type=submit]",
            "confirmed": "#saved-id",
            "rejected": ".form-error",
        } | overrides
        return await submit_form(page, step_timeout=STEP_TIMEOUT, **options)  # type: ignore[arg-type]
    finally:
        await page.close()


async def probe(context: BrowserContext, email: str) -> oncer.ProbeResult:
    return await search_probe(
        context,
        url=f"/opportunities?email={quote(email)}",
        rows=RESULT_ROWS,
        ready="table.results",
        external_ref=lambda row: row.get_attribute("data-id"),
        step_timeout=STEP_TIMEOUT,
    )


def guarded(
    context: BrowserContext, store: SqliteStore, **overrides: str
) -> oncer.Action[str]:
    async def create(opportunity: NewOpportunity) -> str:
        return await submit(context, opportunity, **overrides)

    async def find(
        opportunity: NewOpportunity, ctx: oncer.Context
    ) -> oncer.ProbeResult:
        return await probe(context, opportunity.email)

    return oncer.wrap(
        create,
        type="crm.create_opportunity",
        keys=lambda opportunity: {"email": opportunity.email},
        probe=find,
        classify_error=classify_browser_error,
        external_ref=str,
        visibility_delay=0,
        # One logged-in session per account: never two runs driving it at once.
        lease_keys=lambda opportunity: ["account:demo"],
        store=store,
    )


async def run(
    context: BrowserContext, store: SqliteStore, **overrides: str
) -> oncer.OncerResult[str]:
    result = await guarded(context, store, **overrides)(CARLOS)
    assert isinstance(result, oncer.OncerResult)
    return result


async def test_a_clean_submit_commits_with_the_saved_id(
    browser_context: BrowserContext, store: SqliteStore, http: httpx.AsyncClient
) -> None:
    result = await run(browser_context, store)
    assert result.status is oncer.Status.COMMITTED
    assert result.value == "1"
    assert result.external_ref == "1"
    assert await saved(http) == 1


@pytest.mark.parametrize(
    ("fault", "resolved_by", "attempts"),
    [
        # Saved, but no confirmation appeared: the probe finds the record.
        ("drop_response", "probe", 1),
        ("error_after_commit", "probe", 1),
        # Never saved: the probe says not_found, so it retries once.
        ("drop_before_save", "response", 2),
    ],
)
async def test_unknown_submits_end_committed_exactly_once(
    browser_context: BrowserContext,
    store: SqliteStore,
    http: httpx.AsyncClient,
    fault: str,
    resolved_by: str,
    attempts: int,
) -> None:
    await set_faults(http, **{fault: True, "times": 1})

    result = await run(browser_context, store)

    assert result.status is oncer.Status.COMMITTED
    assert result.attempts == attempts
    row = await store.get(result.action_id)
    assert (row.resolved_by, row.external_ref) == (resolved_by, "1")
    assert await saved(http) == 1


async def test_without_oncer_a_retry_creates_a_duplicate(
    browser_context: BrowserContext, http: httpx.AsyncClient
) -> None:
    await set_faults(http, drop_response=True, times=1)
    for _ in range(2):  # a plain "retry on timeout" loop
        try:
            await submit(browser_context, CARLOS)
            break
        except SubmitOutcomeUnknown:
            continue
    assert await saved(http) == 2


async def test_a_rejected_form_fails_without_saving(
    browser_context: BrowserContext, store: SqliteStore, http: httpx.AsyncClient
) -> None:
    invalid = NewOpportunity(name="Carlos", email="carlos-at-example.com")
    result = await guarded(browser_context, store)(invalid)

    assert isinstance(result, oncer.OncerResult)
    assert result.status is oncer.Status.FAILED
    row = await store.get(result.action_id)
    assert row.last_error is not None and "valid email" in row.last_error


async def test_a_rejected_duplicate_raises_a_definite_failure(
    browser_context: BrowserContext, http: httpx.AsyncClient
) -> None:
    await set_faults(http, reject_duplicates=True)
    await submit(browser_context, CARLOS)
    with pytest.raises(oncer.DefinitiveFailure, match="already exists"):
        await submit(browser_context, CARLOS)
    assert await saved(http) == 1


async def test_a_failure_before_the_click_is_definite(
    browser_context: BrowserContext, store: SqliteStore, http: httpx.AsyncClient
) -> None:
    result = await run(browser_context, store, submit="button#missing")
    assert result.status is oncer.Status.FAILED
    assert await saved(http) == 0


async def test_a_click_that_raises_partway_is_unknown(
    browser_context: BrowserContext,
    http: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    click = Locator.click

    async def click_then_break(self: Locator, **options: object) -> None:
        await click(self, **options)  # type: ignore[arg-type]
        raise PlaywrightError("navigation interrupted")

    monkeypatch.setattr(Locator, "click", click_then_break)
    with pytest.raises(SubmitOutcomeUnknown):
        await submit(browser_context, CARLOS)
    assert await saved(http) == 1


async def test_neither_confirmed_nor_rejected_is_unknown(
    browser_context: BrowserContext, http: httpx.AsyncClient
) -> None:
    await set_faults(http, error_after_commit=True)
    with pytest.raises(SubmitOutcomeUnknown):
        await submit(browser_context, CARLOS)
    # Without a `rejected` selector, only confirmation counts.
    with pytest.raises(SubmitOutcomeUnknown):
        await submit(browser_context, CARLOS, rejected=None)  # type: ignore[arg-type]


async def test_the_probe_uses_its_own_page_while_the_action_page_hangs(
    browser_context: BrowserContext, http: httpx.AsyncClient
) -> None:
    await set_faults(http, drop_response=True, times=1)
    hanging = asyncio.create_task(submit(browser_context, CARLOS))
    await asyncio.sleep(0.5)  # the save is done; its page is still waiting
    pages_before = len(browser_context.pages)

    found = await probe(browser_context, CARLOS.email)

    assert found.kind == "found"
    assert found.external_ref == "1"
    assert len(browser_context.pages) == pages_before  # its tab was closed
    with pytest.raises(SubmitOutcomeUnknown):
        await hanging


async def test_probe_counts_rows(
    browser_context: BrowserContext, http: httpx.AsyncClient
) -> None:
    assert (await probe(browser_context, CARLOS.email)).kind == "not_found"
    for _ in range(2):
        await submit(browser_context, CARLOS)
    ambiguous = await probe(browser_context, CARLOS.email)
    assert (ambiguous.kind, ambiguous.evidence) == ("ambiguous", {"matches": 2})


async def test_probe_external_ref_may_be_sync_or_absent(
    browser_context: BrowserContext,
) -> None:
    await submit(browser_context, CARLOS)
    url = f"/opportunities?email={quote(CARLOS.email)}"
    plain = await search_probe(browser_context, url=url, rows=RESULT_ROWS)
    assert (plain.kind, plain.external_ref) == ("found", None)
    named = await search_probe(
        browser_context, url=url, rows=RESULT_ROWS, external_ref=lambda row: "fixed"
    )
    assert named.external_ref == "fixed"


def test_classify_browser_error() -> None:
    assert classify_browser_error(SubmitOutcomeUnknown("x")) == "ambiguous"
    assert classify_browser_error(PlaywrightError("x")) == "ambiguous"
    assert classify_browser_error(ValueError("x")) is None
