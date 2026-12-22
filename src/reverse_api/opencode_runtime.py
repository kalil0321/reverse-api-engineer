"""OpenCode server discovery and managed startup.

rae speaks OpenCode 2's HTTP API, under ``/api`` with Basic auth as ``opencode``. It reuses a server already listening
at the configured URL. On this machine, when none answers, it starts the pinned npm release through ``npx`` with a
password of its own, and stops it when rae exits.
"""

from __future__ import annotations

import asyncio
import atexit
import math
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import warnings
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, TypeGuard
from urllib.parse import unquote, urlparse, urlsplit, urlunsplit

import httpx2 as httpx

from .config import DEFAULT_OPENCODE_PROVIDER
from .runtime_commands import resolve_windows_command
from .utils import get_config_path

DEFAULT_OPENCODE_BASE_URL = "http://127.0.0.1:4096"
DEFAULT_OPENCODE_PACKAGE = "@opencode/cli@2.6.6"  # an exact version, as for every npx package rae runs
TESTED_OPENCODE_VERSION = (2, 6, 6)
OPENCODE_USERNAME = "opencode"  # the only user OpenCode 2 accepts
OPENCODE_INSTALL = "npm i -g @opencode/cli"
_PASSWORD_ENV = ("OPENCODE_PASSWORD", "OPENCODE_SERVER_PASSWORD")  # OpenCode 2 reads both, the first one first
_START_TIMEOUT_SECONDS = 120.0
HTTP_RETRY_ATTEMPTS = 3
HTTP_RETRY_BASE_DELAY = 1.0
HTTP_RETRY_MAX_DELAY = 30.0

_PROCESS: subprocess.Popen[bytes] | None = None
_PROCESS_URL: str | None = None
_PROCESS_ENV_OVERRIDES: dict[str, str] = {}
_PROCESS_LOCK = threading.Lock()
_ATEXIT_REGISTERED = False
_MANAGED_PASSWORD: str | None = None  # printed by the server rae started; never put in its environment
_PASSWORD_LINE = re.compile(r"server password (\S+)")
_WARNED_PLAIN: set[str] = set()  # servers already warned about, once per process


class OpenCodeSetupError(RuntimeError):
    """Raised when a local OpenCode server cannot be prepared."""


class OpenCodeAuthError(OpenCodeSetupError):
    """The server wants a password rae does not have."""


@dataclass(frozen=True)
class OpenCodeServerStatus:
    """Result of locating or starting the OpenCode server."""

    health: dict[str, Any]
    started: bool = False
    package: str | None = None
    version_warning: str | None = None


def opencode_password(base_url: str | None = None) -> str:
    """The password rae sends: the one the server rae started printed, else the user's."""
    process = _PROCESS
    if base_url is not None and _MANAGED_PASSWORD is not None and base_url == _PROCESS_URL and process and process.poll() is None:
        return _MANAGED_PASSWORD
    for name in _PASSWORD_ENV:
        value = os.environ.get(name, "")
        if value:
            return value
    return ""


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


def _tool_capable(model: dict[str, Any]) -> bool:
    capabilities = model.get("capabilities")
    return not isinstance(capabilities, dict) or capabilities.get("tools") is not False


def _active(model: dict[str, Any]) -> bool:
    return str(model.get("status") or "active").casefold() == "active" and model.get("enabled") is not False


def opencode_model_is_selectable(model: object) -> TypeGuard[dict[str, Any]]:
    """Return whether a catalog model is active and supports the tools RAE needs."""
    return isinstance(model, dict) and _active(model) and _tool_capable(model)


def opencode_model_is_free(provider_id: str, model_id: str, model: dict[str, Any]) -> bool:
    """Return whether a catalog entry is explicitly a free OpenCode model."""
    # One price per context tier.
    tiers = model.get("cost")
    tiers = [tiers] if isinstance(tiers, dict) else tiers
    if not isinstance(tiers, list) or not tiers or not all(isinstance(tier, dict) for tier in tiers):
        return model_id.casefold().endswith("-free")
    no_cost = all(tier.get("input") == 0 and tier.get("output") == 0 for tier in tiers)
    return no_cost and (provider_id == "opencode" or model_id.casefold().endswith("-free"))


def _model_references(
    providers: list[dict[str, Any]],
    defaults: dict[str, Any],
    *,
    provider_id: str | None = None,
    free_only: bool = False,
    limit: int = 5,
) -> list[str]:
    references: list[str] = []
    for provider in providers:
        current_provider = str(provider.get("id") or "")
        if not current_provider or (provider_id is not None and current_provider != provider_id):
            continue
        models = provider.get("models")
        if not isinstance(models, dict):
            continue
        ordered_ids = list(models)
        default_model = defaults.get(current_provider)
        if default_model in models:
            ordered_ids.remove(default_model)
            ordered_ids.insert(0, default_model)
        for model_id in ordered_ids:
            model = models.get(model_id)
            if not opencode_model_is_selectable(model):
                continue
            if free_only and not opencode_model_is_free(current_provider, str(model_id), model):
                continue
            reference = f"{current_provider}/{model_id}"
            if reference not in references:
                references.append(reference)
            if len(references) == limit:
                return references
    return references


async def get_opencode_model_catalog(
    client: httpx.AsyncClient, location: Mapping[str, str] | None = None, *, wait: float = 15.0
) -> dict[str, Any]:
    """OpenCode's usable models by provider: ``{"providers": [{"id", "name", "models": {id: model}}], "default": {provider: model}}``."""
    params = dict(location or {})
    try:
        # A server that just started lists its models a moment later.
        deadline = time.monotonic() + wait
        while True:
            models = opencode_data(await opencode_request(client, "GET", "/api/model", params=params, timeout=10.0))
            if models or time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.5)
        providers = opencode_data(await opencode_request(client, "GET", "/api/provider", params=params, timeout=10.0))
        default = opencode_data(await opencode_request(client, "GET", "/api/model/default", params=params, timeout=10.0))
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 401:
            raise OpenCodeAuthError(_auth_message(str(client.base_url).rstrip("/"))) from e
        attempts, elapsed = retry_stats(e.response)
        suffix = f" after {attempts} attempts ({elapsed:.1f}s)" if attempts > 1 else ""
        raise OpenCodeSetupError(f"OpenCode could not list its models (HTTP {e.response.status_code} from {e.request.url.path}){suffix}.") from e
    except httpx.RequestError as e:
        raise OpenCodeSetupError(f"Could not read the OpenCode model catalog: {str(e) or type(e).__name__}") from e
    except ValueError as e:
        raise OpenCodeSetupError(f"OpenCode returned an invalid model catalog: {e}") from e
    if not isinstance(models, list):
        raise OpenCodeSetupError("OpenCode returned an invalid model catalog from /api/model.")

    names = {str(p.get("id")): str(p.get("name") or "") for p in providers if isinstance(p, dict)} if isinstance(providers, list) else {}
    grouped: dict[str, dict[str, Any]] = {}
    for model in models:
        if not isinstance(model, dict) or not model.get("providerID") or not model.get("id"):
            continue
        provider_id = str(model["providerID"])
        entry = grouped.setdefault(provider_id, {"id": provider_id, "name": names.get(provider_id, ""), "models": {}})
        entry["models"][str(model["id"])] = model
    defaults = (
        {str(default["providerID"]): str(default["id"])}
        if isinstance(default, dict) and default.get("providerID") and default.get("id")
        else {}
    )
    return {"providers": list(grouped.values()), "default": defaults}


def _offers(payload: dict[str, Any], provider_id: str, model_id: str) -> bool:
    provider = next((p for p in payload["providers"] if isinstance(p, dict) and p.get("id") == provider_id), None)
    return isinstance(provider, dict) and isinstance(_dict_of(provider.get("models")).get(model_id), dict)


def _resolve(payload: dict[str, Any], provider_id: str, model_id: str, aliases: Mapping[str, str] | None = None) -> tuple[str, str]:
    """The pair to use. A model the provider offers keeps its name; else a shorthand in ``aliases`` names the model
    it stands for. Under the default provider, a model written as `provider/model`, as OpenCode writes models, names a
    connected provider. Another configured provider is kept: gateway model IDs such as OpenRouter's `openai/gpt-5`
    start with the name of a provider too."""
    if _offers(payload, provider_id, model_id):
        return provider_id, model_id
    alias = (aliases or {}).get(model_id)
    if alias and _offers(payload, provider_id, alias):
        return provider_id, alias
    prefix, slash, rest = model_id.partition("/")
    connected = any(isinstance(p, dict) and p.get("id") == prefix for p in payload["providers"])
    if slash and rest and provider_id in (DEFAULT_OPENCODE_PROVIDER, prefix) and connected:
        alias = (aliases or {}).get(rest)
        if not _offers(payload, prefix, rest) and alias and _offers(payload, prefix, alias):
            return prefix, alias
        return prefix, rest
    return provider_id, model_id


def opencode_model_reference(provider_id: str, model_id: str) -> tuple[str, str]:
    """`ollama/<model>` under the default provider is an Ollama model, which rae checks and configures itself. Its name
    keeps the prefix: a model can be named so, and the full name is looked for before the one without it."""
    if provider_id == DEFAULT_OPENCODE_PROVIDER and isinstance(model_id, str) and model_id.startswith("ollama/"):
        return "ollama", model_id
    return provider_id, model_id


def _dict_of(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


async def validate_opencode_model(
    client: httpx.AsyncClient,
    provider_id: str,
    model_id: str,
    location: Mapping[str, str] | None = None,
    *,
    wait: float = 0.0,
    aliases: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Validate the configured pair before creating a session or starting agent work, and return the pair to use.

    ``wait`` gives a server that just started time to list the models of its slower providers.
    """

    payload = await get_opencode_model_catalog(client, location)
    deadline = time.monotonic() + wait
    while not _offers(payload, *_resolve(payload, provider_id, model_id, aliases)) and time.monotonic() < deadline:
        await asyncio.sleep(1.0)
        payload = await get_opencode_model_catalog(client, location, wait=0)
    provider_id, model_id = _resolve(payload, provider_id, model_id, aliases)
    providers = [provider for provider in payload["providers"] if isinstance(provider, dict)]
    raw_defaults = payload.get("default")
    defaults = raw_defaults if isinstance(raw_defaults, dict) else {}
    provider = next((item for item in providers if item.get("id") == provider_id), None)
    free_models = _model_references(providers, defaults, free_only=True)

    if provider is None:
        available = ", ".join(str(item.get("id")) for item in providers if item.get("id")) or "none"
        raise OpenCodeSetupError(
            f"Invalid OpenCode model pairing: provider {provider_id!r} is not connected. "
            f"Connected providers: {available}.{_hints([], free_models)} Change OpenCode Provider and OpenCode Model in /settings."
        )

    models = provider.get("models")
    models = models if isinstance(models, dict) else {}
    model = models.get(model_id)
    if not isinstance(model, dict):
        suggestions = _model_references(providers, defaults, provider_id=provider_id)
        raise OpenCodeSetupError(
            f"Invalid OpenCode model pairing: {provider_id}/{model_id} is not available."
            f"{_hints(suggestions, free_models)} Change OpenCode Model in /settings."
        )
    if not _tool_capable(model):
        suggestions = _model_references(providers, defaults, provider_id=provider_id)
        raise OpenCodeSetupError(
            f"OpenCode model {provider_id}/{model_id} does not support tool calling, which RAE requires."
            f"{_hints(suggestions, free_models)}"
        )
    return provider_id, model_id


def _hints(suggestions: list[str], free_models: list[str]) -> str:
    free = [model for model in free_models if model not in suggestions]
    tried = f" Try: {', '.join(suggestions)}." if suggestions else ""
    return tried + (f" Free options currently available: {', '.join(free)}." if free else "")


def _config_manager_snapshot() -> dict[str, Any]:
    """Load config defaults merged with the user's RAE config."""

    try:
        from .config import ConfigManager

        return ConfigManager(get_config_path()).config.copy()
    except Exception:
        return {}


def opencode_base_url() -> str:
    """Return the OpenCode server URL, with an environment override."""

    env = os.environ.get("OPENCODE_BASE_URL", "").strip()
    url = env or str(_config_manager_snapshot().get("opencode_base_url") or DEFAULT_OPENCODE_BASE_URL)
    _remember_credentials(url)
    return url.rstrip("/")


def opencode_npx_package() -> str:
    """Return the npm package used for managed OpenCode startup."""

    env = os.environ.get("RAE_OPENCODE_PACKAGE", "").strip()
    if env:
        package, source = env, "RAE_OPENCODE_PACKAGE"
    else:
        package, source = str(_config_manager_snapshot().get("opencode_npx_package") or DEFAULT_OPENCODE_PACKAGE), "opencode_npx_package"
    if _npm_name(package) == "opencode-ai":
        raise OpenCodeSetupError(
            f"{source} names {package}, OpenCode 1, but rae needs OpenCode 2: "
            f"unset it to use {DEFAULT_OPENCODE_PACKAGE}, or set it to an @opencode/cli release."
        )
    return package


def _npm_name(spec: str) -> str:
    """The package an npm spec installs, through an alias (`name@npm:package@version`) too."""
    spec = spec.strip()
    spec = spec.split("@npm:", 1)[1] if "@npm:" in spec else spec.removeprefix("npm:")
    if spec.startswith("@"):
        scope, _, rest = spec[1:].partition("/")
        return f"@{scope}/{rest.partition('@')[0]}"
    return spec.partition("@")[0]


def opencode_auto_start() -> bool:
    """Return whether RAE may start OpenCode when no server is listening."""

    env = os.environ.get("RAE_OPENCODE_AUTO_START")
    if env is not None:
        return env.strip().lower() not in {"0", "false", "no", "off"}
    return bool(_config_manager_snapshot().get("opencode_auto_start", True))


def opencode_silence_limit(default: float = 600.0) -> float:
    """Return how long OpenCode may send nothing before the turn stops, in seconds."""

    env = os.environ.get("RAE_OPENCODE_SILENCE_LIMIT", "").strip()
    if env:
        try:
            value = float(env)
        except ValueError:
            value = 0.0
        if math.isfinite(value) and value > 0:
            return value
    configured = _config_manager_snapshot().get("opencode_silence_limit")
    if isinstance(configured, (int, float)) and not isinstance(configured, bool) and math.isfinite(configured) and configured > 0:
        return float(configured)
    return default


LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


# A URL starts at any short scheme, and runs to whitespace, a quote or the next URL's start, after its credentials, which
# may hold a quote themselves. The bounded scheme keeps the search linear on any text.
_URL_START = re.compile(r"[A-Za-z][A-Za-z0-9+.-]{0,31}://")
_AUTHORITY_END = re.compile(r"[/?#\s]")
_URL_END = re.compile(r"[\s'\"]")


def _without_secrets(url: str) -> str:
    """The URL without credentials, query or fragment, which may hold secrets; only its scheme and host when it does
    not parse."""
    try:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))
    except ValueError:
        scheme, _, rest = url.partition("://")
        authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
        return f"{scheme}://{authority.rpartition('@')[2]}"


def url_spans(text: str) -> Iterator[tuple[int, int]]:
    """Where each URL in a text starts and ends."""
    at = 0
    while (start := _URL_START.search(text, at)) is not None:
        authority = _AUTHORITY_END.search(text, start.end())
        credentials = text.rfind("@", start.end(), authority.start() if authority else len(text))
        body = credentials + 1 if credentials >= 0 else start.end()
        stop, following = _URL_END.search(text, body), _URL_START.search(text, body)
        at = min(match.start() for match in (stop, following) if match) if stop or following else len(text)
        yield start.start(), at


def redact_urls(text: str) -> str:
    """Text, an error's say, without the secrets rae knows and with every URL in it stripped of what may hold one. It
    never fails, and is meant for text before any markup is added around it."""
    pieces, at = [], 0
    for start, end in url_spans(text):
        pieces += [text[at:start], _without_secrets(text[start:end])]
        at = end
    pieces.append(text[at:])
    shown = "".join(pieces)
    for secret in _known_secrets():
        shown = shown.replace(secret, "***")
    return shown


_SECRET_MIN = 4  # shorter values would be found in ordinary words
_ADDRESS_SECRETS: set[str] = set()  # the credentials in the server address rae was configured with


def _remember_credentials(url: str) -> None:
    try:
        netloc = urlsplit(url).netloc
    except ValueError:
        netloc = url.partition("://")[2].split("/", 1)[0]
    userinfo = netloc.rpartition("@")[0]
    if userinfo:
        password = userinfo.partition(":")[2]
        _ADDRESS_SECRETS.update(value for value in (userinfo, password, unquote(password)) if value)


def _known_secrets() -> list[str]:
    """The passwords rae holds: the one its own server printed, the user's, and those in the configured address."""
    values = {_MANAGED_PASSWORD or "", *(os.environ.get(name, "") for name in _PASSWORD_ENV), *_ADDRESS_SECRETS}
    return sorted((value for value in values if len(value) >= _SECRET_MIN), key=len, reverse=True)


def display_url(url: str) -> str:
    """A server's address as rae shows and saves it. The whole string is the URL: a password with a space stays out."""
    return _without_secrets(url.strip())


def is_local_url(base_url: str) -> bool:
    """A server on this machine, which rae may start itself."""
    return urlparse(base_url).hostname in LOOPBACK_HOSTS


def _health_timeout(base_url: str) -> float:
    # A server on another machine answers over the network, often through a proxy.
    return 2.0 if is_local_url(base_url) else 10.0


def _server_address(base_url: str) -> tuple[str, int]:
    parsed = urlparse(base_url)
    host = parsed.hostname
    if parsed.scheme != "http" or not host or parsed.path not in {"", "/"}:
        raise OpenCodeSetupError(
            f"Cannot auto-start OpenCode for {display_url(base_url)!r}. Use a plain local http URL or start the custom server yourself."
        )
    if host not in LOOPBACK_HOSTS:
        raise OpenCodeSetupError(f"Refusing to auto-start OpenCode on non-loopback host {host!r}. Start that server yourself or disable auto-start.")
    try:
        port = parsed.port or 80
    except ValueError as e:
        raise OpenCodeSetupError(f"Invalid OpenCode server URL {base_url!r}: {e}") from e
    return host, port


def _start_managed_server(
    base_url: str,
    env_overrides: Mapping[str, str] | None = None,
) -> tuple[subprocess.Popen[bytes], str, bool]:
    """Start the configured OpenCode npm package once for this process. ``env_overrides`` None takes the one running."""

    global _ATEXIT_REGISTERED, _MANAGED_PASSWORD, _PROCESS, _PROCESS_ENV_OVERRIDES, _PROCESS_URL

    desired_env = dict(env_overrides or {})

    with _PROCESS_LOCK:
        if _PROCESS is not None and _PROCESS.poll() is None:
            if _PROCESS_URL != base_url:
                raise OpenCodeSetupError(
                    f"RAE already manages OpenCode at {display_url(_PROCESS_URL or '')}; "
                    f"it cannot also start {display_url(base_url)} in the same process."
                )
            if env_overrides is not None and _PROCESS_ENV_OVERRIDES != desired_env:
                raise OpenCodeSetupError("The managed OpenCode server needs different provider configuration; restart it and retry.")
            return _PROCESS, opencode_npx_package(), False

        host, port = _server_address(base_url)
        npx = shutil.which("npx")
        if npx is None or shutil.which("node") is None:
            raise OpenCodeSetupError(
                "OpenCode is not running and Node.js/npx is unavailable. Install Node.js 20+ or start `opencode serve` manually."
            )

        package = opencode_npx_package()
        try:
            argv = resolve_windows_command([npx, "-y", package, "serve", "--hostname", host, "--port", str(port)])
        except ValueError as e:
            raise OpenCodeSetupError(str(e)) from e
        child_env = os.environ.copy()
        child_env.update(desired_env)
        # Without one, the server makes its own password and prints it. One given through the environment would
        # reach every tool the agent runs.
        for name in _PASSWORD_ENV:
            child_env.pop(name, None)
        try:
            process = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=child_env,
                start_new_session=True,
            )
        except OSError as e:
            raise OpenCodeSetupError(f"Could not start `{package}` through npx: {e}") from e

        _MANAGED_PASSWORD = None
        _PROCESS = process
        _PROCESS_URL = base_url
        threading.Thread(target=_read_server_output, args=(process,), name="rae-opencode-output", daemon=True).start()
        _PROCESS_ENV_OVERRIDES = desired_env
        if not _ATEXIT_REGISTERED:
            atexit.register(stop_managed_opencode_server)
            _ATEXIT_REGISTERED = True
        return process, package, True


def _read_server_output(process: subprocess.Popen[bytes]) -> None:
    """Takes the password the server prints, then drains its output so that it never blocks on a full pipe."""
    global _MANAGED_PASSWORD
    if process.stdout is None:
        return
    for raw in process.stdout:
        match = _PASSWORD_LINE.search(raw.decode("utf-8", "replace"))
        if match and _MANAGED_PASSWORD is None and _PROCESS is process:
            _MANAGED_PASSWORD = match[1]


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
) -> OpenCodeServerStatus:
    """Reuse a healthy server or start the configured OpenCode release locally.

    ``env_overrides`` is the provider configuration the run needs: a server rae started with other settings is started
    again with these. None, for a caller that only reads, takes the server as it runs.
    """

    try:
        health = await _ready_server_info(client, base_url)
        version_warning = opencode_version_warning(health, base_url)
        desired_env = dict(env_overrides or {})
        with _PROCESS_LOCK:
            restart_managed = (
                env_overrides is not None
                and _PROCESS is not None
                and _PROCESS.poll() is None
                and _PROCESS_URL == base_url
                and _PROCESS_ENV_OVERRIDES != desired_env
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
        if not opencode_auto_start():
            raise OpenCodeSetupError(
                f"OpenCode is not responding at {display_url(base_url)} and automatic startup is disabled. Run `opencode serve` first."
            ) from initial_error

    process, package, started = _start_managed_server(base_url, env_overrides)
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise OpenCodeSetupError(f"`npx -y {package} serve` exited with status {process.returncode} before becoming healthy.")
        try:
            if started and _MANAGED_PASSWORD is None:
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


def stop_managed_opencode_server() -> None:
    """Stop the OpenCode child process started by RAE, if any."""

    global _MANAGED_PASSWORD, _PROCESS, _PROCESS_ENV_OVERRIDES, _PROCESS_URL

    with _PROCESS_LOCK:
        process = _PROCESS
        _PROCESS = None
        _PROCESS_URL = None
        _PROCESS_ENV_OVERRIDES = {}
        _MANAGED_PASSWORD = None

    if process is None:
        return
    if sys.platform == "win32":
        _stop_windows_tree(process)
        return
    # npx -> node -> opencode: the launcher can exit and leave the server listening. It was started in a session of
    # its own, so its process group holds the whole tree, whether the launcher is still there or not.
    if process.poll() is None:
        try:
            process.terminate()
        except OSError:
            pass
    _stop_group(process.pid)
    if process.poll() is None:
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


def _stop_windows_tree(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    # npx.cmd -> node -> opencode: terminating only the launcher leaves
    # the server listening. Kill its tree while the parent PID still exists.
    taskkill = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
    try:
        result = subprocess.run(
            [taskkill, "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5, check=False,
        )
        if result.returncode == 0:
            process.wait(timeout=3)
            return
    except (OSError, subprocess.TimeoutExpired):
        pass  # Best-effort parent cleanup if taskkill is unavailable.
    try:
        process.terminate()
    except OSError:
        return
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=3)


def _stop_group(pid: object, grace: float = 3.0) -> None:
    """SIGTERM to a process group, then SIGKILL once the grace period ends with any of its members left."""
    # Only a real child's id: process group 1 is everything the init process leads.
    if not isinstance(pid, int) or pid <= 1 or not hasattr(os, "killpg"):
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        return  # no such group: everything in it already exited
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        try:
            os.killpg(pid, 0)
        except OSError:
            return
        time.sleep(0.05)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass
