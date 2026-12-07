import asyncio

import oncer
from oncer.demo import Contact, DemoCrm, Timing

crm = DemoCrm(Timing())  # saves, then times out on the first call; search lags 1s


def find_contact(contact: Contact) -> oncer.ProbeResult:
    found = crm.search(contact.email)
    if len(found) == 1:
        return oncer.ProbeResult.found(found[0])
    return oncer.ProbeResult.ambiguous() if found else oncer.ProbeResult.not_found()


@oncer.action(
    type="crm.create_contact",
    keys=lambda contact: {"email": contact.email.lower()},
    probe=find_contact,
    visibility_delay=1.5,  # at least the time search takes to show a new record
    external_ref=str,  # the call returns the new record's ID
)
async def create_contact(contact: Contact) -> str:
    return await crm.create(contact)


ana = Contact(name="Ana Souza", email="ana@example.com")
result = asyncio.run(create_contact.run(ana))
print(result.status, result.external_ref)  # COMMITTED c_1
print(result.agent_message)
