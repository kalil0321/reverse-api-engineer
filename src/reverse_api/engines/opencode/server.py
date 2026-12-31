"""OpenCode server discovery and managed startup.

rae speaks OpenCode 2's HTTP API, under ``/api`` with Basic auth as ``opencode``. It reuses a server already listening
at the configured URL. On this machine, when none answers, it starts the pinned npm release through ``npx`` with a
password of its own, and stops it when rae exits.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx2 as httpx

from . import managed
from .client import HTTP_RETRY_ATTEMPTS, _exponential_backoff, is_transient_http_status, opencode_auth, retry_after_delay
from .managed import _PASSWORD_ENV, _PROCESS_LOCK, _start_managed_server, opencode_password, stop_managed_opencode_server
from .settings import (
    DEFAULT_OPENCODE_BASE_URL,
    OPENCODE_USERNAME,
    TESTED_OPENCODE_VERSION,
    OpenCodeAuthError,
    OpenCodeSetupError,
    opencode_auto_start,
)
from .urls import display_url, is_local_url

OPENCODE_INSTALL = "npm i -g @opencode/cli"
_START_TIMEOUT_SECONDS = 120.0


@dataclass(frozen=True)
class OpenCodeServerStatus:
    """Result of locating or starting the OpenCode server."""

    health: dict[str, Any]
    started: bool = False
    package: str | None = None
    version_warning: str | None = None


def _parse_version(value: object) -> tuple[int, int, int] | None:
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)", str(value or "").strip())
    if match is None:
        return None
    return int(match[1]), int(match[2]), int(match[3])


def _format_version(version: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in version)


def _too_old(version: object, base_url: str) -> str:
    tested = _format_version(TESTED_OPENCODE_VERSION)
    return (
        f"OpenCode v{version} answers at {display_url(base_url)}, but rae needs OpenCode 2 (tested with v{tested}). "
        f"Stop that server so rae can start its own, or update it: {OPENCODE_INSTALL}."
    )


def _auth_message(base_url: str) -> str:
    where = "" if not is_local_url(base_url) else ", or stop that server so rae can start its own"
    shown = display_url(base_url)
    sent = opencode_password(base_url)
    source = next((name for name in _PASSWORD_ENV if sent and os.environ.get(name) == sent), None)
    if source:
        message = f"OpenCode at {shown} refused the password in {source} (user {OPENCODE_USERNAME}): set it to the server's{where}."
    else:
        message = (
            f"OpenCode at {shown} wants a password: set OPENCODE_PASSWORD to the one `opencode serve` printed "
            f"(user {OPENCODE_USERNAME}){where}."
        )
    username = os.environ.get("OPENCODE_SERVER_USERNAME", "").strip()
    if username and username != OPENCODE_USERNAME:
        message += f" OPENCODE_SERVER_USERNAME is not used: OpenCode 2 has the one user {OPENCODE_USERNAME}."
    # OpenCode 1 asks for a password the same way, and rae cannot tell the two apart without it.
    return f"{message} If that server is OpenCode 1, update it: rae needs OpenCode 2 ({OPENCODE_INSTALL})."


def opencode_version_warning(health: dict[str, Any], base_url: str = DEFAULT_OPENCODE_BASE_URL) -> str | None:
    """A word on a version rae was not tested with. A server older than OpenCode 2 cannot be used at all."""

    raw_version = health.get("version")
    version = _parse_version(raw_version)
    tested = _format_version(TESTED_OPENCODE_VERSION)
    if version is None:
        return f"OpenCode did not report its version; rae is tested with v{tested}."
    if version[0] < TESTED_OPENCODE_VERSION[0]:
        raise OpenCodeSetupError(_too_old(raw_version, base_url))
    if version[0] > TESTED_OPENCODE_VERSION[0]:
        return f"OpenCode v{raw_version} is newer than v{tested}, the version rae is tested with: if a run fails, tell us."
    if version < TESTED_OPENCODE_VERSION:
        return f"OpenCode v{raw_version} is older than v{tested}, the version rae is tested with: if a run fails, update it ({OPENCODE_INSTALL})."
    return None


def _health_timeout(base_url: str) -> float:
    # A server on another machine answers over the network, often through a proxy.
    return 2.0 if is_local_url(base_url) else 10.0


class _Starting(Exception):
    """A server still starting (503) or returning another transient HTTP status."""

    def __init__(self, message: str, *, status_code: int = 503, delay: float | None = None, transient: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.delay = delay
        self.transient = transient


async def _server_info(client: httpx.AsyncClient, base_url: str, timeout: float) -> dict[str, Any]:
    """The server's ``/api/info``. Raises for a server rae cannot use, an OpenCode 1 one included."""
    response = await client.get("/api/info", timeout=timeout)
    if response.status_code == 401:
        raise OpenCodeAuthError(_auth_message(base_url))
    if response.status_code == 503:
        raise _Starting(f"{display_url(base_url)} answered 503", status_code=503, delay=retry_after_delay(response), transient=False)
    if is_transient_http_status(response.status_code):
        raise _Starting(
            f"{display_url(base_url)} answered {response.status_code}",
            status_code=response.status_code,
            delay=retry_after_delay(response),
            transient=True,
        )
    try:
        info = response.json() if response.status_code == 200 else None
    except ValueError:
        info = None
    if isinstance(info, dict) and info.get("version"):
        return info
    # OpenCode 1 has no /api/info, and OpenCode 2's web app answers unknown paths with a page.
    try:
        legacy = (await client.get("/global/health", timeout=timeout)).json()
    except (httpx.HTTPError, ValueError):
        legacy = None
    if isinstance(legacy, dict) and legacy.get("version"):
        raise OpenCodeSetupError(_too_old(legacy["version"], base_url))
    raise OpenCodeSetupError(
        f"{display_url(base_url).rstrip('/')}/api/info did not answer as an OpenCode 2 server (HTTP {response.status_code}). "
        "Check opencode_base_url, and any proxy in front of the server."
    )


async def _ready_server_info(client: httpx.AsyncClient, base_url: str, wait: float = 30.0) -> dict[str, Any]:
    """The info of a server already listening, once it has finished starting."""
    deadline: float | None = None
    transient_attempts = 0
    transient_started: float | None = None
    while True:
        try:
            return await _server_info(client, base_url, _health_timeout(base_url))
        except _Starting as e:
            now = time.monotonic()
            if e.transient:
                transient_started = transient_started if transient_started is not None else now
                transient_attempts += 1
                if transient_attempts >= HTTP_RETRY_ATTEMPTS:
                    elapsed = now - transient_started
                    raise OpenCodeSetupError(
                        f"{display_url(base_url).rstrip('/')}/api/info did not answer as an OpenCode 2 server "
                        f"(HTTP {e.status_code}) after {transient_attempts} attempts ({elapsed:.1f}s). "
                        "Check opencode_base_url, and any proxy in front of the server."
                    ) from e
                delay = e.delay if e.delay is not None else _exponential_backoff(transient_attempts - 1)
                await asyncio.sleep(delay)
                continue
            deadline = deadline if deadline is not None else now + wait
            if now >= deadline:
                raise OpenCodeSetupError(f"OpenCode at {display_url(base_url)} is still starting after {wait:.0f}s (HTTP 503).") from e
            delay = e.delay if e.delay is not None else 0.25
            await asyncio.sleep(min(delay, max(0.0, deadline - now)))


async def ensure_opencode_server(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    env_overrides: Mapping[str, str] | None = None,
    timeout: float = _START_TIMEOUT_SECONDS,
    own: bool = False,
) -> OpenCodeServerStatus:
    """Reuse a healthy server or start the configured OpenCode release locally.

    ``env_overrides`` is the provider configuration the run needs: a server rae started with other settings is started
    again with these. None, for a caller that only reads, takes the server as it runs. ``own`` starts one whatever
    listens and whatever the auto-start setting says, and never uses another.
    """

    try:
        if own:
            raise httpx.ConnectError("a server of the run's own is wanted")
        health = await _ready_server_info(client, base_url)
        version_warning = opencode_version_warning(health, base_url)
        desired_env = dict(env_overrides or {})
        with _PROCESS_LOCK:
            restart_managed = (
                env_overrides is not None
                and managed._PROCESS is not None
                and managed._PROCESS.poll() is None
                and managed._PROCESS_URL == base_url
                and managed._PROCESS_ENV_OVERRIDES != desired_env
            )
        if not restart_managed:
            return OpenCodeServerStatus(health=health, version_warning=version_warning)
        if not opencode_auto_start():
            raise OpenCodeSetupError(
                "The OpenCode server rae started needs other provider settings for this run, and automatic startup is "
                "disabled: restart rae, or turn OpenCode auto-start back on."
            )
        stop_managed_opencode_server()
    except httpx.RequestError as initial_error:
        if not is_local_url(base_url):
            raise OpenCodeSetupError(
                f"OpenCode is not responding at {display_url(base_url)} ({type(initial_error).__name__}: {initial_error or 'no details'}). "
                "rae only starts OpenCode on this machine: start `opencode serve` on that host and check the URL."
            ) from initial_error
        if not own and not opencode_auto_start():
            raise OpenCodeSetupError(
                f"OpenCode is not responding at {display_url(base_url)} and automatic startup is disabled. Run `opencode serve` first."
            ) from initial_error

    process, package, started = _start_managed_server(base_url, env_overrides)
    if own and not started:
        raise OpenCodeSetupError("the sandboxed run could not get an OpenCode server of its own")
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise OpenCodeSetupError(f"`npx -y {package} serve` exited with status {process.returncode} before becoming healthy.")
        try:
            if started and managed._MANAGED_PASSWORD is None:
                raise _Starting("no password printed yet")
            client.auth = opencode_auth(base_url)
            health = await _server_info(client, base_url, 2.0)
            try:
                version_warning = opencode_version_warning(health, base_url)
            except OpenCodeSetupError:
                if started:
                    stop_managed_opencode_server()
                raise
            return OpenCodeServerStatus(
                health=health,
                started=started,
                package=package,
                version_warning=version_warning,
            )
        except OpenCodeSetupError:
            if started:
                stop_managed_opencode_server()
            raise
        except (httpx.RequestError, _Starting) as e:
            last_error = e
            delay = e.delay if isinstance(e, _Starting) and e.delay is not None else 0.25
            await asyncio.sleep(min(delay, max(0.0, deadline - time.monotonic())))

    if started:
        stop_managed_opencode_server()
    raise OpenCodeSetupError(f"Timed out after {timeout:.0f}s waiting for `npx -y {package} serve` at {display_url(base_url)}.") from last_error
