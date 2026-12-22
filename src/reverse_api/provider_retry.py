"""Shared provider-boundary retry, Retry-After parsing, and configurable session timeouts."""

from __future__ import annotations

import asyncio
import math
import os
import random
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, TypeVar

T = TypeVar("T")

DEFAULT_SESSION_TIMEOUT = 600.0
DEFAULT_RETRY_ATTEMPTS = 3
DEFAULT_RETRY_BASE_DELAY = 1.0
DEFAULT_RETRY_MAX_DELAY = 30.0

SESSION_TIMEOUT_ENV = "RAE_SESSION_TIMEOUT"
RETRY_ATTEMPTS_ENV = "RAE_PROVIDER_RETRY_ATTEMPTS"

_STATUS_PATTERN = re.compile(r"\b(408|425|429|500|502|503|504|520|522|524)\b")
_RETRY_AFTER_PATTERN = re.compile(r"retry[- ]after[:=\s]+(\d+(?:\.\d+)?)", re.IGNORECASE)


def session_timeout(default: float = DEFAULT_SESSION_TIMEOUT) -> float:
    """Session/silence timeout in seconds, configurable via ``RAE_SESSION_TIMEOUT``."""
    raw = os.environ.get(SESSION_TIMEOUT_ENV, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value) or value <= 0:
        return default
    return value


def provider_retry_attempts(default: int = DEFAULT_RETRY_ATTEMPTS) -> int:
    """Maximum total attempts for a transient provider call, configurable via ``RAE_PROVIDER_RETRY_ATTEMPTS``."""
    raw = os.environ.get(RETRY_ATTEMPTS_ENV, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= 1 else default


def is_transient_status(status: int) -> bool:
    """Return True for HTTP statuses that are safe to retry (408, 425, 429, and 5xx)."""
    return status in (408, 425, 429) or 500 <= status < 600


def parse_retry_after(raw: str | None, *, max_delay: float = DEFAULT_RETRY_MAX_DELAY) -> float | None:
    """Parse a ``Retry-After`` header value (delta-seconds or HTTP-date), clamped to ``[0.0, max_delay]``."""
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            dt = parsedate_to_datetime(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            delay = (dt - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
        return min(max(delay, 0.0), max_delay) if math.isfinite(delay) else None
    return min(max(seconds, 0.0), max_delay) if math.isfinite(seconds) else None


def _extract_status_from_obj(obj: Any) -> int | None:
    for attr in ("status_code", "status"):
        val = getattr(obj, attr, None)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
    return None


def _extract_retry_after_from_obj(obj: Any, *, max_delay: float = DEFAULT_RETRY_MAX_DELAY) -> float | None:
    headers = getattr(obj, "headers", None)
    if headers is not None and hasattr(headers, "get"):
        raw = headers.get("retry-after") or headers.get("Retry-After")
        if isinstance(raw, str):
            parsed = parse_retry_after(raw, max_delay=max_delay)
            if parsed is not None:
                return parsed
    retry_after_attr = getattr(obj, "retry_after", None)
    if isinstance(retry_after_attr, (int, float)) and not isinstance(retry_after_attr, bool):
        if math.isfinite(float(retry_after_attr)):
            return min(max(float(retry_after_attr), 0.0), max_delay)
    return None


def extract_transient_error(
    exc: BaseException,
    *,
    max_delay: float = DEFAULT_RETRY_MAX_DELAY,
) -> tuple[int, float | None] | None:
    """Inspect an exception chain for a transient HTTP status (408/425/429/5xx) and optional Retry-After.

    Returns ``(status_code, retry_after_seconds)`` if the error is transient, else ``None``.
    """
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        response = getattr(cur, "response", None)
        status = _extract_status_from_obj(cur)
        if status is None and response is not None:
            status = _extract_status_from_obj(response)

        retry_after = _extract_retry_after_from_obj(cur, max_delay=max_delay)
        if retry_after is None and response is not None:
            retry_after = _extract_retry_after_from_obj(response, max_delay=max_delay)

        if status is not None:
            return (status, retry_after) if is_transient_status(status) else None

        msg = str(cur)
        if msg:
            match = _STATUS_PATTERN.search(msg)
            if match:
                parsed_status = int(match.group(1))
                if is_transient_status(parsed_status):
                    if retry_after is None:
                        ra_match = _RETRY_AFTER_PATTERN.search(msg)
                        if ra_match:
                            retry_after = parse_retry_after(ra_match.group(1), max_delay=max_delay)
                    return parsed_status, retry_after

        cur = cur.__cause__ or cur.__context__
    return None


def compute_backoff(
    retry_index: int,
    retry_after: float | None = None,
    *,
    base_delay: float = DEFAULT_RETRY_BASE_DELAY,
    max_delay: float = DEFAULT_RETRY_MAX_DELAY,
) -> float:
    """Seconds to wait before retry ``retry_index`` (0-based), honoring ``retry_after`` when present."""
    if retry_after is not None and math.isfinite(retry_after):
        return min(max(retry_after, 0.0), max_delay)
    jitter = random.uniform(0.8, 1.2)
    return min(base_delay * (2.0**retry_index) * jitter, max_delay)


def format_elapsed(seconds: float) -> str:
    """Format elapsed seconds compactly, e.g. ``41 s``."""
    return f"{max(0, round(seconds))} s"


def format_provider_failure(status: int | str, attempts: int, elapsed: float, detail: str | None = None) -> str:
    """Format a provider failure with status, attempt count, and elapsed time."""
    unit = "attempt" if attempts == 1 else "attempts"
    base = f"provider {status} after {attempts} {unit} ({format_elapsed(elapsed)})"
    if detail and detail.strip():
        return f"{base}: {detail.strip()}"
    return base


class ProviderRetryError(RuntimeError):
    """Raised when a transient provider error persists across all retry attempts."""

    def __init__(
        self,
        status_code: int,
        attempts: int,
        elapsed: float,
        cause: BaseException,
    ) -> None:
        self.status_code = status_code
        self.attempts = attempts
        self.elapsed = elapsed
        self.cause = cause
        super().__init__(format_provider_failure(status_code, attempts, elapsed, str(cause)))


async def retry_provider_call(
    fn: Callable[[], Awaitable[T]],
    *,
    max_attempts: int | None = None,
    base_delay: float = DEFAULT_RETRY_BASE_DELAY,
    max_delay: float = DEFAULT_RETRY_MAX_DELAY,
    on_retry: Callable[[int, int, int, float], None] | None = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> T:
    """Execute ``fn`` and retry transient provider errors (408/425/429/5xx).

    Honors ``Retry-After`` (capped at ``max_delay``) or uses exponential backoff with jitter.
    Raises ``ProviderRetryError`` with attempt count and elapsed time once attempts are exhausted.
    Non-transient exceptions are re-raised immediately untouched.
    """
    attempts_limit = max(1, max_attempts if max_attempts is not None else provider_retry_attempts())
    started = time.monotonic()
    attempt = 1
    while True:
        try:
            return await fn()
        except Exception as exc:
            transient = extract_transient_error(exc, max_delay=max_delay)
            if transient is None:
                raise
            status_code, retry_after = transient
            if attempt >= attempts_limit:
                raise ProviderRetryError(status_code, attempt, time.monotonic() - started, exc) from exc
            delay = compute_backoff(attempt - 1, retry_after, base_delay=base_delay, max_delay=max_delay)
            if on_retry is not None:
                on_retry(attempt, attempts_limit, status_code, delay)
            await sleep(delay)
            attempt += 1
