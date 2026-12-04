"""A shadow-mode action against the demo CRM, for `shadow-report --import`.

The CRM's address comes from ONCER_TEST_CRM_URL; nothing leaves this machine.
"""

import os

import httpx

import oncer
from apps.demo_crm.client import (
    NewOpportunity,
    classify_api_error,
    create_opportunity,
    find_opportunity,
)

NEXT_FAULTS: dict[str, dict[str, str]] = {}
"""Faults for the next create of each email, e.g. {"a@x": {"drop_response": "true"}}."""


def _client() -> httpx.AsyncClient:
    # A short timeout, so dropped responses become timeouts quickly.
    return httpx.AsyncClient(base_url=os.environ["ONCER_TEST_CRM_URL"], timeout=0.5)


async def find(opportunity: NewOpportunity) -> oncer.ProbeResult:
    async with _client() as http:
        return await find_opportunity(http, opportunity.email)


async def create(opportunity: NewOpportunity) -> int:
    faults = NEXT_FAULTS.pop(opportunity.email, None)
    async with _client() as http:
        return await create_opportunity(http, opportunity, faults)


create_opportunity_in_shadow = oncer.wrap(
    create,
    type="test.crm.create_opportunity",
    keys=lambda opportunity: {"email": opportunity.email},
    probe=find,
    classify_error=classify_api_error,
    store_payload=True,
    mode="shadow",
)
