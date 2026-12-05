import asyncio

import oncer


class Rejected(Exception):
    """What your client raises when the system answers 422."""


@oncer.action(
    type="crm.create_contact",
    keys=lambda email: {"email": email.lower()},
    # Tell Oncer which errors are definite rejections; None keeps the default.
    classify_error=lambda error: "definitive" if isinstance(error, Rejected) else None,
)
async def create_contact(email: str) -> str:
    if "@" not in email:
        raise Rejected("422: invalid email")
    if email.startswith("slow"):
        raise TimeoutError("no reply")  # unclassified: UNKNOWN, never FAILED
    if email.startswith("blocked"):
        raise oncer.DefinitiveFailure("the CRM refused this contact")
    return "c_1"


async def main() -> None:
    for email in ("not-an-email", "blocked@example.com", "slow@example.com"):
        result = await create_contact.run(email)
        print(f"{email}: {result.status}")
    # not-an-email: FAILED
    # blocked@example.com: FAILED
    # slow@example.com: UNKNOWN (no probe, so it needs a person)


asyncio.run(main())
