from __future__ import annotations

import logging
import os
import random
import time
from typing import Callable, TypeVar

import openai

log = logging.getLogger(__name__)

T = TypeVar("T")

# Transient provider errors worth retrying. Client errors (400/401/404 ...) are not.
RETRYABLE_ERRORS: tuple[type[BaseException], ...] = (
    openai.RateLimitError,
    openai.APITimeoutError,
    openai.APIConnectionError,
    openai.InternalServerError,
)


def _int_env(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, "") or default))
    except ValueError:
        return default


def call_with_retries(
    fn: Callable[[], T],
    *,
    what: str,
    max_retries: int | None = None,
    base_delay_s: float = 1.0,
    max_delay_s: float = 30.0,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """
    Run `fn` and retry transient OpenAI-compatible API failures with exponential
    backoff and jitter. Retries default to LLM_MAX_RETRIES (env, default 4).
    """
    retries = _int_env("LLM_MAX_RETRIES", 4) if max_retries is None else max(0, max_retries)
    attempt = 0
    while True:
        try:
            return fn()
        except RETRYABLE_ERRORS as exc:
            if attempt >= retries:
                raise
            delay = min(max_delay_s, base_delay_s * (2**attempt)) * (0.5 + random.random() / 2)
            attempt += 1
            log.warning("%s failed (%s); retry %d/%d in %.1fs", what, type(exc).__name__, attempt, retries, delay)
            sleep(delay)
