import pytest
from pydantic import ValidationError

from oncer.core.models import (
    ActionPatch,
    EventType,
    Mode,
    NewAction,
    NewEvent,
    NewShadowIssue,
)
from oncer.core.redact import redact


def new_action(**overrides: object) -> NewAction:
    fields: dict[str, object] = {
        "action_id": "act_one",
        "action_type": "crm.create_contact",
        "connector": "crm",
        "business_keys": redact({"email": "a@example.com"}, ()),
        "payload_hash": "hash-1",
        "mode": Mode.ENFORCE,
    }
    fields.update(overrides)
    return NewAction.model_validate(fields)


def test_unknown_event_types_are_rejected() -> None:
    with pytest.raises(ValidationError):
        NewEvent(action_id="act_one", type="made_up")


@pytest.mark.parametrize(
    "build",
    [
        lambda: NewEvent(
            action_id="a",
            type=EventType.PROBE_RUN,
            data={"password": "p"},
        ),
        lambda: ActionPatch(evidence={"token": "t"}),
        lambda: ActionPatch(last_error="Bearer abc"),
        lambda: new_action(business_keys={"email": "a@example.com"}),
    ],
)
def test_unredacted_data_cannot_reach_the_store(build: object) -> None:
    with pytest.raises(ValidationError):
        build()  # type: ignore[operator]


@pytest.mark.parametrize(
    "value", ["probe", "response", "native_idempotency", "human:jay"]
)
def test_resolved_by_accepts_known_resolvers(value: str) -> None:
    assert ActionPatch(resolved_by=value).resolved_by == value


@pytest.mark.parametrize("value", ["llm", "human:", "Probe", ""])
def test_resolved_by_rejects_anything_else(value: str) -> None:
    with pytest.raises(ValidationError):
        ActionPatch(resolved_by=value)


@pytest.mark.parametrize(
    "error_type", ["", "bad phone +5511999990000", "Error: x", "1Error"]
)
def test_shadow_issue_error_type_must_be_a_class_name(error_type: str) -> None:
    with pytest.raises(ValidationError):
        NewShadowIssue(
            action_type="crm.x",
            connector="crm",
            issue="invalid_business_keys",
            error_type=error_type,
        )


def test_shadow_issue_rejects_unknown_issue_types() -> None:
    with pytest.raises(ValidationError):
        NewShadowIssue(action_type="crm.x", connector="crm", issue="made_up")
