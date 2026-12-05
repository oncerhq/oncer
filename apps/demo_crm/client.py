"""The API case: a plain httpx client for the demo CRM, and a probe for it.

This is what an integrator writes for a system without idempotency keys: a create
call, a search-by-business-key probe, and a rule for which errors are definite.
"""

from collections.abc import Mapping

import httpx
from pydantic import BaseModel

from oncer import ProbeResult, classify_http_status
from oncer.core.failures import ErrorClass


class NewOpportunity(BaseModel):
    """An opportunity to create."""

    name: str
    email: str
    phone: str = ""
    notes: str = ""


async def create_opportunity(
    http: httpx.AsyncClient,
    opportunity: NewOpportunity,
    faults: Mapping[str, str] | None = None,
) -> int:
    """Create an opportunity; return its ID. `faults` go in the query string."""
    response = await http.post(
        "/api/opportunities", params=faults, json=opportunity.model_dump()
    )
    response.raise_for_status()
    return int(response.json()["id"])


class Opportunity(BaseModel):
    """An opportunity as the CRM returns it."""

    id: int
    name: str
    email: str


async def search_opportunities(
    http: httpx.AsyncClient, email: str
) -> list[Opportunity]:
    """The opportunities with this email that search can see."""
    response = await http.get("/api/opportunities", params={"email": email})
    response.raise_for_status()
    return [Opportunity.model_validate(found) for found in response.json()]


async def find_opportunity(http: httpx.AsyncClient, email: str) -> ProbeResult:
    """Probe by email: no match, exactly one, or more than one (ambiguous)."""
    matches = await search_opportunities(http, email)
    if not matches:
        return ProbeResult.not_found(evidence={"matches": 0})
    if len(matches) > 1:
        return ProbeResult.ambiguous(evidence={"matches": len(matches)})
    return ProbeResult.found(external_ref=str(matches[0].id), evidence={"matches": 1})


def classify_api_error(error: BaseException) -> ErrorClass | None:
    """HTTP errors by status; anything else (timeouts, lost connections) is unknown."""
    if isinstance(error, httpx.HTTPStatusError):
        return classify_http_status(error.response.status_code)
    return None
