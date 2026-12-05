"""An API probe for the demo CRM: start it with `uv run python -m apps.demo_crm`."""

import asyncio
import os

import httpx

import oncer

CRM_URL = os.environ.get("CRM_URL", "http://127.0.0.1:8100")
crm = httpx.AsyncClient(base_url=CRM_URL, timeout=0.5)


async def find_opportunity(email: str, name: str) -> oncer.ProbeResult:
    """Search by business key: 0 matches, exactly 1, or more (ambiguous)."""
    response = await crm.get("/api/opportunities", params={"email": email})
    response.raise_for_status()  # a failed search raises: Oncer probes again later
    matches = [item for item in response.json() if item["name"] == name]
    if not matches:
        return oncer.ProbeResult.not_found()
    if len(matches) > 1:
        return oncer.ProbeResult.ambiguous({"ids": [m["id"] for m in matches]})
    return oncer.ProbeResult.found(str(matches[0]["id"]))


@oncer.action(
    type="crm.create_opportunity",
    keys=lambda email, name: {"email": email.lower(), "name": name.casefold()},
    probe=find_opportunity,
    external_ref=str,
    # The demo CRM has no search delay unless told to; 1s is a margin. Use at least
    # your own system's delay here.
    visibility_delay=1.0,
    classify_error=lambda error: (
        oncer.classify_http_status(error.response.status_code)
        if isinstance(error, httpx.HTTPStatusError)
        else None  # timeouts and lost connections: UNKNOWN
    ),
)
async def create_opportunity(email: str, name: str) -> int:
    response = await crm.post("/api/opportunities", json={"email": email, "name": name})
    response.raise_for_status()
    return int(response.json()["id"])


async def main() -> None:
    # For the next save only, the demo CRM saves, then never answers: a timeout.
    await crm.post("/_admin/faults", json={"drop_response": True, "times": 1})
    result = await create_opportunity.run("ana@example.com", "Website redesign")
    print(result.status, result.external_ref)  # COMMITTED, the ID the probe found
    await crm.aclose()


asyncio.run(main())
