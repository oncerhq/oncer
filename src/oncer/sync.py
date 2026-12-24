"""Using Oncer from plain (non-async) code.

All sync calls share one background event loop owned by Oncer, because a store's
connection belongs to the loop that opened it.
"""

import asyncio
import atexit
import functools
import logging
import threading
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from oncer.core.results import OncerResult

T = TypeVar("T")
R = TypeVar("R")

logger = logging.getLogger("oncer")

_CLOSE_TIMEOUT_SECONDS = 5.0
_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None


def run_blocking(coroutine: Coroutine[Any, Any, T]) -> T:
    """Run `coroutine` on Oncer's background loop and wait for its result.

    Any: coroutines' send and yield types are irrelevant here.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        coroutine.close()
        raise RuntimeError(
            "run_sync can't be used inside a running event loop; await the action"
        )
    return asyncio.run_coroutine_threadsafe(coroutine, _background_loop()).result()


def wrap(
    function: Callable[..., R], **options: Any
) -> Callable[..., "R | OncerResult[R]"]:
    """Like `oncer.wrap`, but returns a plain function for sync code.

    Any: the options are forwarded unchanged to `oncer.wrap`, which checks them.
    """
    from oncer.action import wrap as wrap_action

    guarded = wrap_action(function, **options)

    @functools.wraps(function)
    def call(*args: object, **kwargs: object) -> "R | OncerResult[R]":
        # A direct call: in shadow mode, exactly what the function returns.
        return run_blocking(guarded(*args, **kwargs))

    return call


def close() -> None:
    """Close the store that sync calls opened. Runs automatically at exit.

    Safe to call any number of times, before anything was opened, or after the
    loop has stopped. It never raises; a failure is logged at debug level only,
    so exit stays quiet.
    """
    from oncer.config import close_current_store

    loop = _loop
    if loop is None or loop.is_closed() or not loop.is_running():
        return
    try:
        future = asyncio.run_coroutine_threadsafe(close_current_store(), loop)
        future.result(timeout=_CLOSE_TIMEOUT_SECONDS)
    except Exception as error:
        logger.debug("oncer: closing the sync store failed (%s)", type(error).__name__)


atexit.register(close)


def _background_loop() -> asyncio.AbstractEventLoop:
    global _loop
    with _lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            thread = threading.Thread(
                target=_loop.run_forever, name="oncer-sync-loop", daemon=True
            )
            thread.start()
        return _loop
