"""Run one routing step under an absolute deadline and discard a late result.

Kept free of the routing, state and auth modules so every routing path can import it.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from contextvars import ContextVar, copy_context
from typing import Any

from ucode import metrics


class MissOwner:
    """Settles one bounded call: its result is accepted in time, or the boundary reports the miss.

    The boundary publishes the call's routing observation once, at settlement, so a late or
    abandoned selection never adds a sample or drops the timeout. The selection hands over its
    labels, workspace and failure reason, so that sample keeps the HTTP-status labels.
    """

    def __init__(
        self, deadline: float | None = None, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._deadline = deadline
        # None until a selection starts, then "selecting"; "selected" and "expired" are final.
        self._state: str | None = None
        self.selection_started = False
        self.selection_at: float | None = None
        self.selection_ended_at: float | None = None
        self.reason: str | None = None
        self.labels: dict[str, Any] = {}
        self.workspace: str | None = None

    def _before_deadline(self) -> bool:
        return self._deadline is None or self._clock() < self._deadline

    def begin_selection(self) -> bool:
        """Whether a selection may start: False once the deadline has passed or a miss is claimed."""
        with self._lock:
            if self._state is None and self._before_deadline():
                self._state = "selecting"
                self.selection_started = True
                self.selection_at = self._clock()
                return True
            return False

    def finish_selection(
        self,
        reason: str | None,
        *,
        labels: dict[str, Any] | None = None,
        workspace: str | None = None,
    ) -> None:
        """Record a selection's outcome; a selection that ends late claims the miss instead."""
        with self._lock:
            if self._state in (None, "selecting"):
                if self._before_deadline():
                    self._state = "selected"
                    self.selection_ended_at = self._clock()
                    self.reason = reason
                    self.labels = dict(labels or {})
                    self.workspace = workspace
                else:
                    self._state = "expired"

    def settle(self, finished: bool) -> bool:
        """Whether the boundary accepts the call's result; False claims the miss for the boundary.

        Acceptance needs the call to complete before the deadline, so the telemetry ownership
        never decides routing and the boundary never waits past its deadline.
        """
        with self._lock:
            if finished and self._state != "expired" and self._before_deadline():
                return True
            if self._state in (None, "selecting", "selected"):
                self._state = "expired"
            return False


# The bounded call's owner, read by ``routing.select_route``.
miss_owner: ContextVar[MissOwner | None] = ContextVar("miss_owner", default=None)


def commit[T](
    deadline: float | None,
    action: Callable[[], T],
    *,
    lock: Callable[[float | None], AbstractContextManager[Any]] | None = None,
    record: Callable[[T, float | None], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> T | None:
    """The only path to a visible effect of a bounded call.

    Acceptance is decided first, inside the budget: the lock is taken, the deadline checked, the
    result computed, and the deadline checked again. Only an accepted result is returned. The
    ``record`` log writes then run with the budget left as their lock timeout, so a held log
    skips its record and never delays the reply past the deadline.
    """
    timeout = None if deadline is None else max(0.0, deadline - clock())
    try:
        with lock(timeout) if lock is not None else nullcontext():
            if deadline is not None and clock() >= deadline:
                return None
            result = action()
            if deadline is not None and clock() >= deadline:
                return None
    except TimeoutError:
        return None
    if record is not None:
        record(result, None if deadline is None else max(0.0, deadline - clock()))
    return result


def report_selection(
    started: float,
    reason: str | BaseException | None,
    *,
    clock: Callable[[], float] = time.monotonic,
    owner: MissOwner | None = None,
) -> None:
    """Publish one routing observation: a duration only after a selection, a failure on fallback."""
    trigger = metrics.routing_trigger()
    if owner is not None and owner.selection_started:
        # A routing decision is timed from its selection, not from the spawn's attachment lookup.
        # It ends when the selection returns, not when the boundary reports, so work after the
        # selection (a decline check, for instance) does not inflate the decision.
        begin = owner.selection_at if owner.selection_at is not None else started
        end = owner.selection_ended_at if owner.selection_ended_at is not None else clock()
        metrics.record(
            metrics.ROUTING_DECISION_DURATION_MS,
            (end - begin) * 1000,
            workspace=owner.workspace,
            **{**owner.labels, "routing_trigger": trigger},
        )
    if reason is not None:
        metrics.failure(
            metrics.ROUTING_DECISION_OPERATION,
            reason,
            continued_with_fallback=True,
            routing_trigger=trigger,
        )


def run_with_deadline[T](
    call: Callable[[], T],
    deadline: float | None,
    *,
    message: str | None,
    clock: Callable[[], float] = time.monotonic,
) -> T | None:
    """Discard late results. A bounded call given ``message`` publishes its one observation here
    at settlement; an enclosing call's owner is reused, so one boundary reports the miss."""
    if deadline is None:
        return call()
    if deadline <= clock():
        return None
    started = clock()
    owner = miss_owner.get()
    scope = None
    if owner is None:
        owner = MissOwner(deadline, clock)
        scope = miss_owner.set(owner)
    try:
        context = copy_context()
    finally:
        if scope is not None:
            miss_owner.reset(scope)
    done = threading.Event()
    result: list[T] = []
    errors: list[Exception] = []

    def run() -> None:
        try:
            result.append(context.run(call))
        except Exception as error:  # propagate completed worker failures to the hook
            errors.append(error)
        finally:
            done.set()

    threading.Thread(target=run, daemon=True, name="ug-route-deadline").start()
    finished = done.wait(max(0.0, deadline - clock()))
    if not owner.settle(finished):
        if message is not None:
            report_selection(started, message, clock=clock, owner=owner)
        return None
    if errors:
        # A failure that fell back is published before the hook sees it; a call that never
        # selected and has no message (an auth failure, say) is not a routing decision.
        if message is not None or owner.selection_started:
            report_selection(started, owner.reason or errors[0], clock=clock, owner=owner)
        raise errors[0]
    if message is not None:
        report_selection(started, owner.reason, clock=clock, owner=owner)
    # A worker ended by a BaseException leaves no result; the hook fails open.
    return result[0] if result else None
