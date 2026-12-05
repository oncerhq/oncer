import asyncio

import oncer


@oncer.action(type="portal.submit_claim", keys=lambda claim_id: {"claim": claim_id})
async def submit_claim(claim_id: str) -> str:
    raise TimeoutError("the portal never answered")


async def main() -> None:
    result = await submit_claim.run("CLM-1042")
    print(result.status, result.needs_human)  # UNKNOWN True
    print(result.agent_message)  # don't call again; tell the user it's unconfirmed

    # A person checked the portal and saw the claim.
    await oncer.resolve(
        result.action_id, committed=True, by="jay", note="seen in the portal"
    )
    again = await submit_claim.run("CLM-1042")
    print(again.status)  # COMMITTED: the portal isn't called again


asyncio.run(main())
