"""Exponential backoff with jitter for async functions.

    delay(attempt) = min(cap, base * 2**attempt)        # 0.2, 0.4, 0.8, 1.6, ... up to cap
    actual wait    = delay/2 + random(0, delay/2)       # "equal jitter": never 0, never in lock-step

Use ONLY for operations that are safe to repeat:
  * reads, and opening connections          -> retry on any transient connection error
  * a write transaction that was ROLLED BACK -> retry on deadlock / serialization errors only
Never blindly retry a write after a lost connection: it may already have been committed.
"""
import asyncio
import functools
import logging
import os
import random

log = logging.getLogger("bank.retry")

# looked up at call time so tests can replace it
_sleep = asyncio.sleep


def backoff_delay(attempt: int, base: float, cap: float) -> float:
    """Seconds to wait after failed attempt number `attempt` (0-based)."""
    ceiling = min(cap, base * (2 ** attempt))
    return ceiling / 2 + random.uniform(0, ceiling / 2)


def with_backoff(retry_on, attempts: int | None = None, base: float | None = None, cap: float | None = None):
    """Decorator: retry an async function when it raises one of `retry_on`."""
    attempts = attempts if attempts is not None else int(os.getenv("RETRY_ATTEMPTS", "5"))
    base = base if base is not None else float(os.getenv("RETRY_BASE_DELAY", "0.2"))
    cap = cap if cap is not None else float(os.getenv("RETRY_MAX_DELAY", "5"))

    def decorator(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            for attempt in range(attempts):
                try:
                    return await fn(*args, **kwargs)
                except retry_on as exc:
                    if attempt == attempts - 1:
                        log.error("%s failed after %d attempts: %r", fn.__name__, attempts, exc)
                        raise
                    delay = backoff_delay(attempt, base, cap)
                    log.warning("%s failed (%r); retry %d/%d in %.2fs",
                                fn.__name__, exc, attempt + 1, attempts - 1, delay)
                    await _sleep(delay)

        return wrapper

    return decorator