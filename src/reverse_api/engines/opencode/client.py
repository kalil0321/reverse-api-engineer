"""Requests to an OpenCode server: sign-in, retries and the data of an answer."""

from __future__ import annotations

import asyncio
import math
import os
import random
import time
import warnings
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlparse

import httpx2 as httpx

from .managed import opencode_password
from .settings import OPENCODE_USERNAME, OpenCodeSetupError
from .urls import display_url, is_local_url

HTTP_RETRY_ATTEMPTS = 3
HTTP_RETRY_BASE_DELAY = 1.0
HTTP_RETRY_MAX_DELAY = 30.0
_WARNED_PLAIN: set[str] = set()  # servers already warned about, once per process


def opencode_auth(base_url: str | None = None) -> httpx.BasicAuth:
    return httpx.BasicAuth(OPENCODE_USERNAME, opencode_password(base_url))


def opencode_client(base_url: str, timeout: float = 30.0, *, warn: Callable[[str], None] | None = None) -> httpx.AsyncClient:
    """A client of the OpenCode server at ``base_url``. One on this machine is reached directly: a proxy set in the
    environment would see the password, the one rae's own server printed included.

    Before its first request, the first client of a server reached over plain http says once, through ``warn`` or
    else as a Python warning, that the password crosses the network unencrypted.
    """
    if (plain := _plaintext_warning(base_url)) is not None:
        if warn is not None:
            warn(plain)
        else:
            warnings.warn(plain, stacklevel=2)
    return httpx.AsyncClient(base_url=base_url, timeout=timeout, auth=opencode_auth(base_url), trust_env=not is_local_url(base_url))


def _plaintext_warning(base_url: str) -> str | None:
    if urlparse(base_url).scheme != "http" or is_local_url(base_url) or not opencode_password(base_url) or base_url in _WARNED_PLAIN:
        return None
    _WARNED_PLAIN.add(base_url)
    return (
        f"the OpenCode password goes to {display_url(base_url)} over plain http, readable on the way: "
        "use https to reach a server on another machine."
    )


def opencode_location(base_url: str) -> dict[str, str]:
    """Query parameters that run a request in rae's working directory; a server on another machine keeps its own."""
    return {"location[directory]": os.getcwd()} if is_local_url(base_url) else {}


def opencode_data(response: httpx.Response) -> Any:
    """The ``data`` of an OpenCode 2 answer, which wraps every result."""
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or "data" not in payload:
        raise OpenCodeSetupError(f"OpenCode answered {response.request.method} {response.request.url.path} without data.")
    return payload["data"]


def is_transient_http_status(status: int) -> bool:
    """An HTTP error that asking again may get past: the server busy, rate-limiting, or a proxy in between."""
    return status in (408, 425, 429) or 500 <= status < 600


def retry_after_delay(response: httpx.Response, *, max_delay: float = HTTP_RETRY_MAX_DELAY) -> float | None:
    """Parse ``Retry-After`` as delta-seconds or an HTTP-date, clamped to ``[0.0, max_delay]``."""
    raw = response.headers.get("retry-after")
    if not raw:
        return None
    raw = raw.strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        try:
            dt = parsedate_to_datetime(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            delay = (dt - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
        return min(max(delay, 0.0), max_delay) if math.isfinite(delay) else None
    return min(max(seconds, 0.0), max_delay) if math.isfinite(seconds) else None


def _exponential_backoff(retry_index: int) -> float:
    return min(HTTP_RETRY_BASE_DELAY * (2.0**retry_index) * random.uniform(0.8, 1.2), HTTP_RETRY_MAX_DELAY)


def retry_backoff_delay(retry_index: int, response: httpx.Response) -> float:
    """Seconds to wait before retry ``retry_index`` (0-based), honoring ``Retry-After`` when present."""
    delay = retry_after_delay(response)
    if delay is not None:
        return delay
    return _exponential_backoff(retry_index)


def retry_stats(response: object) -> tuple[int, float]:
    """Return ``(attempts, elapsed_seconds)`` recorded on a response by ``opencode_request``."""
    extensions = getattr(response, "extensions", None)
    if not isinstance(extensions, dict):
        return 1, 0.0
    return int(extensions.get("rae_attempts", 1)), float(extensions.get("rae_elapsed", 0.0))


async def opencode_request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    can_retry: Callable[[], bool] | None = None,
    **kwargs: Any,
) -> httpx.Response:
    """Send an OpenCode HTTP request, retrying transient status codes up to ``HTTP_RETRY_ATTEMPTS`` total attempts.

    Transport errors are never caught or retried.
    """
    started = time.monotonic()
    attempt = 1
    sender = getattr(client, method.lower(), None)
    while True:
        response = await (sender(url, **kwargs) if callable(sender) else client.request(method, url, **kwargs))
        if attempt >= HTTP_RETRY_ATTEMPTS or not isinstance(response.status_code, int) or not is_transient_http_status(response.status_code):
            break
        if can_retry is not None and not can_retry():
            break
        delay = retry_backoff_delay(attempt - 1, response)
        await response.aclose()
        await asyncio.sleep(delay)
        attempt += 1
    extensions = getattr(response, "extensions", None)
    if isinstance(extensions, dict):
        extensions["rae_attempts"] = attempt
        extensions["rae_elapsed"] = time.monotonic() - started
    return response
