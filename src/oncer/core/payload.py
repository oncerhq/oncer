"""Binding a call's arguments and turning them into a JSON payload."""

import inspect
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, get_type_hints

from pydantic import TypeAdapter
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


def rebuild_call(
    function: Callable[..., object], payload: Mapping[str, object]
) -> Call:
    """Turn a stored payload back into a call, rebuilding typed arguments.

    Each value is validated against the parameter's type hint, so a Pydantic model
    stored as a dict comes back as the model. Raises if a value no longer fits.
    """
    signature = call_signature(function)
    hints = get_type_hints(function)
    args: list[object] = []
    kwargs: dict[str, object] = {}
    # Positional while nothing is missing, so a later *args lines up behind them.
    in_order = True
    for name, parameter in signature.parameters.items():
        if name not in payload:
            in_order = False
            continue
        value, hint = payload[name], hints.get(name)
        if parameter.kind is inspect.Parameter.VAR_POSITIONAL:
            args.extend(_typed(item, hint) for item in _as_list(value, name))
        elif parameter.kind is inspect.Parameter.VAR_KEYWORD:
            items = _as_mapping(value, name).items()
            kwargs.update((key, _typed(item, hint)) for key, item in items)
        elif parameter.kind is inspect.Parameter.POSITIONAL_ONLY or (
            parameter.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD and in_order
        ):
            args.append(_typed(value, hint))
        else:
            kwargs[name] = _typed(value, hint)
    return bind_call(signature, tuple(args), kwargs)


# Any: a runtime type hint, which no static type describes.
def _typed(value: object, hint: Any) -> object:
    if hint is None:
        return value
    return TypeAdapter(hint).validate_python(value)


def _as_list(value: object, name: str) -> list[object]:
    if not isinstance(value, list):
        raise TypeError(f"stored *{name} is not a list")
    return value


def _as_mapping(value: object, name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise TypeError(f"stored **{name} is not a mapping")
    return value
