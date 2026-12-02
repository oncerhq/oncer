import json
from dataclasses import dataclass

import pytest
from pydantic import ValidationError

from oncer.core.redact import REDACTED
from oncer.core.results import OncerResult, ProbeResult
from oncer.core.status import Status

SECRET_VALUE = {"id": "c_1", "phone": "+5511999990000", "api_token": "abc"}


def result(value: object = SECRET_VALUE) -> OncerResult[object]:
    return OncerResult[object](
        action_id="act_x",
        status=Status.COMMITTED,
        value=value,
        agent_message="done",
        attempts=1,
        sensitive_fields=("phone",),
    )


def test_value_is_raw_in_memory() -> None:
    assert result().value == SECRET_VALUE


@pytest.mark.parametrize(
    "serialise",
    [
        lambda r: r.model_dump_json(),
        lambda r: json.dumps(r.model_dump(mode="json")),
        repr,
        str,
    ],
)
def test_every_serialised_form_redacts_the_value(serialise: object) -> None:
    text = serialise(result())  # type: ignore[operator]
    assert "+5511999990000" not in text
    assert "abc" not in text


def test_dump_shows_redacted_value_and_omits_sensitive_fields() -> None:
    dumped = result().model_dump(mode="json")
    assert dumped["value"] == {"id": "c_1", "phone": REDACTED, "api_token": REDACTED}
    assert "sensitive_fields" not in dumped


def test_str_is_status_message_and_id() -> None:
    assert str(result()) == "COMMITTED: done (act_x)"


def test_unconvertible_value_serialises_as_type_tag() -> None:
    class Opaque:
        def __repr__(self) -> str:
            return "Opaque(password=hunter2)"

    assert result(Opaque()).redacted_value() == "<Opaque>"
    assert "hunter2" not in result(Opaque()).model_dump_json()


def test_dataclass_value_is_redacted_by_field() -> None:
    @dataclass
    class Contact:
        id: str
        phone: str

    assert result(Contact("c_1", "+55")).redacted_value() == {
        "id": "c_1",
        "phone": REDACTED,
    }


def test_none_value_stays_none() -> None:
    assert result(None).model_dump()["value"] is None


def test_probe_result_factories() -> None:
    assert ProbeResult.found("c_1", {"a": 1}) == ProbeResult(
        kind="found", external_ref="c_1", evidence={"a": 1}
    )
    assert ProbeResult.not_found().kind == "not_found"
    assert ProbeResult.ambiguous([1, 2]).evidence == [1, 2]


def test_probe_result_rejects_unknown_kind() -> None:
    with pytest.raises(ValidationError):
        ProbeResult(kind="maybe")
