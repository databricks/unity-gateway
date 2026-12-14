"""Defer cancellation while bounded subprocess cleanup finishes."""

import signal
from collections.abc import Callable
from contextlib import contextmanager
from types import FrameType
from typing import Any, cast


@contextmanager
def defer_stop_signals():
    pending = []
    handlers = {}

    def defer(signum, frame):
        if not pending:
            pending.append((signum, frame))

    try:
        for name in ("SIGTERM", "SIGALRM", "SIGINT"):
            signum = getattr(signal, name, None)
            handler = signal.getsignal(signum) if signum is not None else None
            if signum is not None and callable(handler):
                handlers[signum] = cast(Callable[[int, FrameType | None], Any], handler)
                signal.signal(signum, defer)
        yield
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)
        if pending:
            signum, frame = pending[0]
            handlers[signum](signum, frame)
