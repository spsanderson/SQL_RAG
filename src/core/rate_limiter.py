"""
Rate Limiter Module.
"""
import math
import threading
import time
from typing import Optional


class RateLimiter:
    """
    Thread-safe Token Bucket Rate Limiter using monotonic time.
    """

    def __init__(self, max_calls: int, period: float):
        """
        Initialize the rate limiter.

        Args:
            max_calls: Maximum number of calls allowed in the period (must be >= 1).
            period: The time period in seconds (must be > 0 and finite).

        Raises:
            ValueError: If max_calls < 1 or period <= 0 or non-finite.
        """
        if isinstance(max_calls, bool) or not isinstance(max_calls, int) or max_calls < 1:
            raise ValueError("max_calls must be an integer >= 1")
        if (
            isinstance(period, bool)
            or not isinstance(period, (int, float))
            or not math.isfinite(period)
            or period <= 0
        ):
            raise ValueError("period must be a finite number > 0")

        self.max_calls = max_calls
        self.period = float(period)
        self.tokens: float = float(max_calls)
        self.last_refill: float = time.monotonic()
        self.lock = threading.Lock()
        self._condition = threading.Condition(self.lock)

    def acquire(
        self,
        blocking: bool = True,
        timeout: Optional[float] = None,
    ) -> bool:
        """
        Acquire a token.

        Args:
            blocking: If True, block until a token is available or timeout expires.
            timeout: Maximum time in seconds to wait if blocking (None waits indefinitely;
                     0 or 0.0 checks immediately without waiting).

        Returns:
            True if a token was acquired, False otherwise.

        Raises:
            ValueError: If timeout is negative or non-finite.
        """
        if timeout is not None:
            if (
                isinstance(timeout, bool)
                or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout)
                or timeout < 0
            ):
                raise ValueError("timeout must be a non-negative finite number")

        deadline = (
            time.monotonic() + float(timeout) if timeout is not None else None
        )

        with self._condition:
            while True:
                self._refill()

                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return True

                if not blocking:
                    return False

                tokens_needed = 1.0 - self.tokens
                wait_time = tokens_needed * (self.period / self.max_calls)

                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    wait_time = min(wait_time, remaining)

                self._condition.wait(timeout=wait_time)

    def _refill(self) -> None:
        """Refill tokens based on monotonic time elapsed."""
        now = time.monotonic()
        elapsed = now - self.last_refill

        if elapsed <= 0:
            return

        refill_amount = elapsed * (self.max_calls / self.period)
        if refill_amount > 0:
            self.tokens = min(float(self.max_calls), self.tokens + refill_amount)
            self.last_refill = now
