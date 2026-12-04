import inspect
from dataclasses import dataclass

import pytest
from pydantic import BaseModel

from oncer.core.context import Context
from oncer.core.errors import UnserialisablePayloadError
from oncer.core.payload import (
    bind_call,
    call_signature,
    rebuild_call,
    takes_context,
)


class Contact(BaseModel):
    email: str


@dataclass
class Note:
    text: str


def create(contact: Contact, note: Note, tags: list[str] | None = None) -> None: ...


def test_binds_arguments_with_defaults_into_json() -> None:
    call = bind_call(
        inspect.signature(create), (Contact(email="a@b.c"),), {"note": Note("hi")}
    )
    assert call.payload == {
        "contact": {"email": "a@b.c"},
        "note": {"text": "hi"},
        "tags": None,
    }
    assert call.args == (Contact(email="a@b.c"), Note("hi"), None)
    assert call.kwargs == {}


def test_keyword_only_arguments_stay_keywords() -> None:
    def f(a: int, *, b: int = 2) -> None: ...

    call = bind_call(inspect.signature(f), (1,), {})
    assert (call.args, call.kwargs) == ((1,), {"b": 2})


def test_unserialisable_arguments_raise() -> None:
    def f(handle: object) -> None: ...

    with pytest.raises(UnserialisablePayloadError):
        bind_call(inspect.signature(f), (object(),), {})


def test_wrong_arguments_raise_type_error() -> None:
    with pytest.raises(TypeError):
        bind_call(inspect.signature(create), (), {})


def test_ctx_is_detected_and_hidden_from_callers() -> None:
    def with_ctx(email: str, ctx: Context) -> None: ...

    assert takes_context(with_ctx)
    assert list(call_signature(with_ctx).parameters) == ["email"]
    assert not takes_context(create)


def test_positional_only_ctx_is_rejected() -> None:
    def bad(ctx: Context, /) -> None: ...

    with pytest.raises(TypeError):
        takes_context(bad)


def test_rebuild_call_turns_a_stored_payload_back_into_typed_arguments() -> None:
    original = bind_call(
        call_signature(create), (Contact(email="a@b.c"), Note("hi")), {}
    )
    rebuilt = rebuild_call(create, original.payload)  # type: ignore[arg-type]
    assert rebuilt.payload == original.payload
    assert rebuilt.args == (Contact(email="a@b.c"), Note("hi"), None)


def every_kind(
    a: int, /, b: str, *rest: int, c: bool = False, **extra: float
) -> None: ...


def test_rebuild_call_handles_every_parameter_kind() -> None:
    stored = {"a": "1", "b": "x", "rest": [2, "3"], "c": True, "extra": {"z": "1.5"}}
    call = rebuild_call(every_kind, stored)
    assert call.args == (1, "x", 2, 3)
    assert call.kwargs == {"c": True, "z": 1.5}


def test_rebuild_call_skips_ctx_and_refuses_payloads_that_no_longer_fit() -> None:
    def with_ctx(contact: Contact, ctx: Context) -> None: ...

    assert rebuild_call(with_ctx, {"contact": {"email": "a@b.c"}}).args == (
        Contact(email="a@b.c"),
    )
    with pytest.raises(ValueError):  # pydantic's ValidationError
        rebuild_call(with_ctx, {"contact": {"name": "no email"}})
    with pytest.raises(TypeError):
        rebuild_call(with_ctx, {})
    with pytest.raises(TypeError, match="not a list"):
        rebuild_call(every_kind, {"a": 1, "b": "x", "rest": "oops"})
    with pytest.raises(TypeError, match="not a mapping"):
        rebuild_call(every_kind, {"a": 1, "b": "x", "extra": [1]})


def test_rebuild_call_lets_a_missing_parameter_take_its_default() -> None:
    def defaults(a: int, b: int = 1, c: int = 2) -> None: ...

    call = rebuild_call(defaults, {"a": 5, "c": 7})
    assert (call.args, call.kwargs) == ((5, 1, 7), {})
