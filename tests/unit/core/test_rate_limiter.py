"""
Tests for Rate Limiter (src/core/rate_limiter.py).
"""
import math
import threading
import time

import pytest

from src.core.rate_limiter import RateLimiter


def test_rate_limiter_parameter_validation():
    """Invalid max_calls or period raises ValueError."""
    with pytest.raises(ValueError):
        RateLimiter(max_calls=0, period=1.0)
    with pytest.raises(ValueError):
        RateLimiter(max_calls=-1, period=1.0)
    with pytest.raises(ValueError):
        RateLimiter(max_calls=True, period=1.0)
    with pytest.raises(ValueError):
        RateLimiter(max_calls=1, period=0)
    with pytest.raises(ValueError):
        RateLimiter(max_calls=1, period=-5.0)
    with pytest.raises(ValueError):
        RateLimiter(max_calls=1, period=math.inf)
    with pytest.raises(ValueError):
        RateLimiter(max_calls=1, period=math.nan)


def test_rate_limiter_allow():
    """Allows max_calls immediate acquisitions and rejects subsequent non-blocking calls."""
    limiter = RateLimiter(max_calls=5, period=1.0)

    for _ in range(5):
        assert limiter.acquire(blocking=False) is True

    assert limiter.acquire(blocking=False) is False


def test_rate_limiter_refill():
    """Tokens refill accurately over monotonic elapsed time."""
    limiter = RateLimiter(max_calls=1, period=0.08)

    assert limiter.acquire(blocking=False) is True
    assert limiter.acquire(blocking=False) is False

    time.sleep(0.1)

    assert limiter.acquire(blocking=False) is True


def test_rate_limiter_blocking():
    """Blocking acquire waits for refill and returns True."""
    limiter = RateLimiter(max_calls=1, period=0.08)

    assert limiter.acquire(blocking=True) is True

    start_time = time.monotonic()
    assert limiter.acquire(blocking=True) is True
    duration = time.monotonic() - start_time

    assert duration >= 0.06


def test_rate_limiter_timeout():
    """Blocking acquire with timeout expires cleanly without overshooting."""
    limiter = RateLimiter(max_calls=1, period=10.0)

    assert limiter.acquire(blocking=True) is True

    start_time = time.monotonic()
    assert limiter.acquire(blocking=True, timeout=0.05) is False
    duration = time.monotonic() - start_time

    assert 0.04 <= duration < 0.25


def test_rate_limiter_zero_timeout_returns_immediately():
    """timeout=0 / 0.0 must not loop infinitely or sleep 100ms."""
    limiter = RateLimiter(max_calls=1, period=10.0)

    # First call succeeds immediately even with timeout=0
    assert limiter.acquire(blocking=True, timeout=0) is True

    # Second call fails immediately without sleeping
    start_time = time.monotonic()
    assert limiter.acquire(blocking=True, timeout=0) is False
    assert limiter.acquire(blocking=True, timeout=0.0) is False
    duration = time.monotonic() - start_time

    assert duration < 0.05


def test_rate_limiter_negative_timeout_raises():
    """Negative timeout raises ValueError."""
    limiter = RateLimiter(max_calls=1, period=1.0)
    with pytest.raises(ValueError):
        limiter.acquire(blocking=True, timeout=-0.5)


def test_rate_limiter_thread_safety():
    """Concurrent threads cannot acquire more tokens than available."""
    limiter = RateLimiter(max_calls=3, period=10.0)
    acquired = []
    lock = threading.Lock()

    def worker():
        if limiter.acquire(blocking=False):
            with lock:
                acquired.append(1)

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(acquired) == 3
