"""Requests to a local model server, tried again while it may still answer."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

import httpx2 as httpx

from ..opencode.client import HTTP_RETRY_ATTEMPTS, is_transient_http_status, retry_backoff_delay, retry_stats


def retry_suffix(attempts: int, elapsed: float) -> str:
    """`` after N attempts (Xs)`` when more than one attempt was made, else empty."""

    return f" after {attempts} attempts ({elapsed:.1f}s)" if attempts > 1 else ""


def attempts_suffix(response: object) -> str:
    """`` after N attempts (Xs)`` recorded on a response by a retry wrapper, else empty."""

    attempts, elapsed = retry_stats(response)
    return retry_suffix(attempts, elapsed)


def _transient(response: httpx.Response) -> bool:
    status = getattr(response, "status_code", None)
    return isinstance(status, int) and is_transient_http_status(status)


def _record_attempts(response: httpx.Response, attempts: int, started: float) -> None:
    extensions = getattr(response, "extensions", None)
    if isinstance(extensions, dict):
        extensions["rae_attempts"] = attempts
        extensions["rae_elapsed"] = time.monotonic() - started


def request_with_retry(send: Callable[[], httpx.Response], *, attempts: int | None = None) -> httpx.Response:
    """Send a synchronous request, retrying transient status codes up to ``attempts`` total attempts."""

    limit = HTTP_RETRY_ATTEMPTS if attempts is None else attempts
    started = time.monotonic()
    attempt = 1
    while True:
        response = send()
        if attempt >= limit or not _transient(response):
            _record_attempts(response, attempt, started)
            return response
        delay = retry_backoff_delay(attempt - 1, response)
        response.close()
        time.sleep(delay)
        attempt += 1


async def request_with_retry_async(send: Callable[[], Awaitable[httpx.Response]], *, attempts: int | None = None) -> httpx.Response:
    """Send an asynchronous request, retrying transient status codes up to ``attempts`` total attempts."""

    limit = HTTP_RETRY_ATTEMPTS if attempts is None else attempts
    started = time.monotonic()
    attempt = 1
    while True:
        response = await send()
        if attempt >= limit or not _transient(response):
            _record_attempts(response, attempt, started)
            return response
        delay = retry_backoff_delay(attempt - 1, response)
        await response.aclose()
        await asyncio.sleep(delay)
        attempt += 1
