import asyncio

from pydantic import BaseModel, field_validator

import oncer


class Contact(BaseModel):
    email: str
    name: str

    # Normalize the input itself: the action ID comes from the keys, and the
    # payload check compares every argument, so both must agree across spellings.
    @field_validator("email")
    @classmethod
    def _normal_email(cls, email: str) -> str:
        return email.strip().lower()


@oncer.action(type="crm.create_contact", keys=lambda c: {"email": c.email})
async def create_contact(contact: Contact) -> str:
    return "c_1"


@oncer.action(
    type="email.send_reminder",
    keys=lambda customer_id: {"customer": customer_id},
    time_bucket="day",  # once per customer per UTC day, not once ever
)
async def send_reminder(customer_id: int) -> None:
    pass


async def main() -> None:
    first = await create_contact.run(Contact(email="Ana@Example.com ", name="Ana"))
    second = await create_contact.run(Contact(email="ana@example.com", name="Ana"))
    print(first.action_id == second.action_id)  # True: the same intent
    print(second.status)  # COMMITTED, from the ledger: no second contact

    try:  # the same key with a different payload is refused, never merged
        await create_contact.run(Contact(email="ana@example.com", name="Ana Souza"))
    except oncer.PayloadConflictError as error:
        print(type(error).__name__)

    print((await send_reminder.run(42)).status)  # COMMITTED


asyncio.run(main())
