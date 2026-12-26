from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Errors that should never be retried (wrong key, bad request, etc.)
_FATAL_SUBSTRINGS = (
    "authentication",
    "invalid_api_key",
    "permission",
    "not found",
    "invalid request",
    "context_length_exceeded",
)


def _is_fatal(exc: Exception) -> bool:
    """Return True if this error should not be retried."""
    msg = str(exc).lower()
    return any(s in msg for s in _FATAL_SUBSTRINGS)


async def call_with_retry(
    coro_factory: Callable[[], Awaitable[T]],
    max_attempts: int = 3,
    backoff_base: float = 2.0,
    max_wait: float = 30.0,
    fallback_factory: Callable[[], Awaitable[T]] | None = None,
) -> T:
    """Call an async coroutine factory with exponential backoff retry.

    Args:
        coro_factory: Zero-arg callable that returns a coroutine.
                      Called fresh on each attempt (not the same coroutine).
        max_attempts: Maximum number of attempts before giving up (or trying fallback).
        backoff_base: Multiplier for wait time between retries (2.0 = 1s, 2s, 4s, ...).
        max_wait: Cap on wait time between retries in seconds.
        fallback_factory: If provided and all retries fail, try this once before raising.

    Returns:
        The result of the coroutine on success.

    Raises:
        The last exception if all attempts (and fallback) fail.
    """
    last_exc: Exception | None = None

    for attempt in range(1, max_attempts + 1):
        try:
            return await coro_factory()
        except Exception as exc:
            last_exc = exc

            if _is_fatal(exc):
                logger.error("Fatal error (will not retry): %s", exc)
                break

            if attempt < max_attempts:
                wait = min(backoff_base ** (attempt - 1), max_wait)
                logger.warning(
                    "Attempt %d/%d failed (%s). Retrying in %.1fs...",
                    attempt,
                    max_attempts,
                    type(exc).__name__,
                    wait,
                )
                await asyncio.sleep(wait)
            else:
                logger.warning("All %d attempts failed. Last error: %s", max_attempts, exc)

    if fallback_factory is not None:
        logger.info("Trying fallback provider...")
        try:
            return await fallback_factory()
        except Exception as exc:
            logger.error("Fallback also failed: %s", exc)
            last_exc = exc

    if last_exc is not None:
        raise last_exc
    raise RuntimeError("call_with_retry exited without a recorded exception")


async def call_provider_with_retry(
    provider,
    system_prompt: str,
    user_prompt: str,
    max_attempts: int = 3,
    backoff_base: float = 2.0,
    fallback_provider=None,
    **kwargs,
) -> str:
    """Convenience wrapper: retry a provider.complete() call.

    If fallback_provider is given and primary fails all retries,
    the fallback is tried once using the same prompts and kwargs.
    """

    def primary():
        return provider.complete(system_prompt, user_prompt, **kwargs)

    def fallback():
        return fallback_provider.complete(system_prompt, user_prompt, **kwargs)

    return await call_with_retry(
        coro_factory=primary,
        max_attempts=max_attempts,
        backoff_base=backoff_base,
        fallback_factory=fallback if fallback_provider else None,
    )
