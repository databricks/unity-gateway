"""Bounded retries for operations whose callers guarantee idempotency."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

from .config import Settings

MAX_ATTEMPTS = 10
T = TypeVar("T")


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int
    base_delay: float
    max_delay: float

    @classmethod
    def from_settings(cls, settings: Settings) -> "RetryPolicy":
        requested = settings.get("retry.max_attempts")
        attempts = max(1, min(MAX_ATTEMPTS, requested))
        return cls(
            attempts,
            settings.get("retry.base_delay"),
            settings.get("retry.max_delay"),
        )

    def delay_after(self, failed_attempt: int) -> float:
        if failed_attempt < 1:
            raise ValueError("attempt numbers start at one")
        return min(self.max_delay, self.base_delay * 2 ** min(failed_attempt - 1, 30))


def run_with_retry(
    operation: Callable[[], T],
    policy: RetryPolicy,
    retryable: tuple[type[Exception], ...] = (TimeoutError,),
    sleep: Callable[[float], None] = time.sleep,
    on_retry: Callable[[int, Exception], None] | None = None,
) -> T:
    """Never sleep after the last attempt or hide non-retryable errors."""
    if policy.max_attempts < 1:
        raise ValueError("max_attempts must be positive")
    for attempt in range(1, policy.max_attempts + 1):
        try:
            return operation()
        except retryable as exc:
            if attempt == policy.max_attempts:
                raise
            if on_retry is not None:
                on_retry(attempt, exc)
            sleep(policy.delay_after(attempt))
    raise AssertionError("unreachable retry state")
