import inspect
from dataclasses import dataclass

import pytest
from pydantic import BaseModel

from oncer.core.context import Context
from oncer.core.errors import UnserialisablePayloadError
from oncer.core.payload import bind_call, call_signature, takes_context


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
