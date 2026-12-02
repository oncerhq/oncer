"""Binding a call's arguments and turning them into a JSON payload."""

import inspect
from collections.abc import Callable
from dataclasses import dataclass

from pydantic_core import PydanticSerializationError, to_jsonable_python

from oncer.core.errors import UnserialisablePayloadError

CONTEXT_PARAMETER = "ctx"


@dataclass(frozen=True)
class Call:
    """One invocation: the arguments as given, and their JSON form for hashing."""

    args: tuple[object, ...]
    kwargs: dict[str, object]
    payload: object


def takes_context(function: Callable[..., object]) -> bool:
    """True if `function` declares a `ctx` parameter that Oncer should fill in."""
    parameter = inspect.signature(function).parameters.get(CONTEXT_PARAMETER)
    if parameter is None:
        return False
    if parameter.kind not in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    ):
        raise TypeError("the ctx parameter must be passable by keyword")
    return True


def call_signature(function: Callable[..., object]) -> inspect.Signature:
    """The signature callers use: the function's, without `ctx`."""
    signature = inspect.signature(function)
    parameters = [
        p for p in signature.parameters.values() if p.name != CONTEXT_PARAMETER
    ]
    return signature.replace(parameters=parameters)


def bind_call(
    signature: inspect.Signature, args: tuple[object, ...], kwargs: dict[str, object]
) -> Call:
    """Bind arguments (defaults applied) and build the JSON payload, or raise."""
    bound = signature.bind(*args, **kwargs)
    bound.apply_defaults()
    try:
        payload = to_jsonable_python(bound.arguments)
    except PydanticSerializationError as error:
        raise UnserialisablePayloadError(
            "action arguments must be JSON-convertible (models, dataclasses,"
            f" dicts, lists, scalars): {error}"
        ) from error
    return Call(args=bound.args, kwargs=dict(bound.kwargs), payload=payload)
