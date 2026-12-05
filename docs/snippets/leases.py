import asyncio

import oncer

LOGIN = "demo"  # one browser session per login: only one form at a time


@oncer.action(
    type="crm.create_opportunity",
    keys=lambda email: {"email": email.lower()},
    lease_keys=lambda email: [f"account:{LOGIN}"],
    lease_wait=10.0,  # seconds to wait while another action holds the login
)
async def create_opportunity(email: str) -> str:
    await asyncio.sleep(0.1)  # fill in and submit the form
    return f"opp for {email}"


async def main() -> None:
    results = await asyncio.gather(
        create_opportunity.run("ana@example.com"),
        create_opportunity.run("bo@example.com"),
    )
    print([str(result.status) for result in results])  # both COMMITTED, in turn


asyncio.run(main())
