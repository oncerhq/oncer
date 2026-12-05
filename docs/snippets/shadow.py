import asyncio

import oncer

calls = 0


@oncer.action(
    type="crm.create_contact",
    keys=lambda email: {"email": email.lower()},
    mode="shadow",  # or oncer.configure(mode="shadow"), or ONCER_MODE=shadow
    store_payload=True,  # lets `oncer shadow-report --probe` check it later
)
async def create_contact(email: str) -> str:
    global calls
    calls += 1
    return f"c_{calls}"


async def main() -> None:
    # Shadow mode returns exactly what the function returns, and never blocks.
    print(await create_contact("ana@example.com"))  # c_1
    print(await create_contact("ana@example.com"))  # c_2: recorded as a duplicate


asyncio.run(main())
# Then: oncer shadow-report --since 7d
