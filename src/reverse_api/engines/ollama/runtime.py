"""Ollama discovery, lifecycle, and OpenCode provider configuration."""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx2 as httpx

from ...paths import get_config_path
from ..opencode.client import HTTP_RETRY_ATTEMPTS, is_transient_http_status, retry_backoff_delay, retry_stats
from ..opencode.urls import display_url

DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"
MIN_OPENCODE_CONTEXT = 65_536
_START_TIMEOUT_SECONDS = 30.0
_LOAD_TIMEOUT_SECONDS = 180.0
_PROBE_RETRY_SECONDS = 10.0  # how long a failing /api/ps that may pass is asked again

_PROCESS: subprocess.Popen[bytes] | None = None
_PROCESS_URL: str | None = None
_PROCESS_CONTEXT_LENGTH: int | None = None
_PROCESS_LOCK = threading.Lock()
_ATEXIT_REGISTERED = False


class OllamaSetupError(RuntimeError):
    """Raised when Ollama or the selected model is not ready for agent use."""


@dataclass(frozen=True)
class OllamaModel:
    """Installed Ollama model metadata relevant to OpenCode."""

    name: str
    size: int
    capabilities: tuple[str, ...]
    context_length: int
    parameter_size: str = ""

    @property
    def supports_tools(self) -> bool:
        return "tools" in self.capabilities

    @property
    def supports_opencode(self) -> bool:
        return self.supports_tools and self.context_length >= MIN_OPENCODE_CONTEXT


@dataclass(frozen=True)
class OllamaStatus:
    """Ollama daemon state and installed models."""

    base_url: str
    models: tuple[OllamaModel, ...]
    started: bool = False
    allocated_context_length: int | None = None

    @property
    def compatible_models(self) -> tuple[OllamaModel, ...]:
        return tuple(model for model in self.models if model.supports_opencode)


@dataclass(frozen=True)
class OllamaProviderSetup:
    """Validated model plus the daemon state used to configure OpenCode."""

    status: OllamaStatus
    model: OllamaModel
    runtime_context_length: int | None = None
    """The context Ollama runs the model with, when it says."""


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


def _config_manager_snapshot() -> dict[str, Any]:
    try:
        from ...config import ConfigManager

        return ConfigManager(get_config_path(), warn=False).config.copy()
    except Exception:
        return {}


def ollama_base_url() -> str:
    """Return the Ollama API URL, with an RAE-specific env override."""

    env = os.environ.get("RAE_OLLAMA_BASE_URL", "").strip()
    if env:
        if "://" not in env:
            env = f"http://{env}"
        return env.rstrip("/")
    configured = str(_config_manager_snapshot().get("ollama_base_url") or DEFAULT_OLLAMA_BASE_URL)
    return configured.rstrip("/")


def ollama_auto_start() -> bool:
    """Return whether RAE may start an installed Ollama daemon."""

    env = os.environ.get("RAE_OLLAMA_AUTO_START")
    if env is not None:
        return env.strip().lower() not in {"0", "false", "no", "off"}
    return bool(_config_manager_snapshot().get("ollama_auto_start", True))


def _context_length(show: dict[str, Any]) -> int:
    """Read the architecture-specific context window returned by /api/show."""

    model_info = show.get("model_info") or {}
    if not isinstance(model_info, dict):
        return 0
    architecture = str(model_info.get("general.architecture") or "").strip()
    keys = [f"{architecture}.context_length"] if architecture else []
    keys.extend(key for key in model_info if str(key).endswith(".context_length") and key not in keys)
    for key in keys:
        try:
            return int(model_info[key])
        except (KeyError, TypeError, ValueError):
            continue
    return 0


def _parse_model(tag: dict[str, Any], show: dict[str, Any]) -> OllamaModel:
    """Merge list metadata from /api/tags with capabilities from /api/show."""

    name = str(tag.get("name") or tag.get("model") or "").strip()
    details = show.get("details") or {}
    if not isinstance(details, dict):
        details = {}
    return OllamaModel(
        name=name,
        size=int(tag.get("size") or 0),
        capabilities=tuple(str(value) for value in show.get("capabilities") or ()),
        context_length=_context_length(show),
        parameter_size=str(details.get("parameter_size") or ""),
    )


async def _load_models(client: httpx.AsyncClient, base_url: str, payload: dict[str, Any]) -> tuple[OllamaModel, ...]:
    """Enrich every installed model with its authoritative /api/show metadata."""

    tags = [raw for raw in payload.get("models", []) if isinstance(raw, dict) and str(raw.get("name") or raw.get("model") or "").strip()]

    async def load(tag: dict[str, Any]) -> OllamaModel:
        name = str(tag.get("name") or tag.get("model")).strip()
        response = await request_with_retry_async(lambda: client.post("/api/show", json={"model": name}))
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            raise OllamaSetupError(
                f"Ollama at {display_url(base_url)} returned HTTP {e.response.status_code} for /api/show ({name}){attempts_suffix(e.response)}."
            ) from e
        try:
            show = response.json()
        except ValueError as e:
            raise OllamaSetupError(f"Ollama returned invalid /api/show metadata for {name!r}.") from e
        if not isinstance(show, dict):
            raise OllamaSetupError(f"Ollama returned invalid /api/show metadata for {name!r}.")
        return _parse_model(tag, show)

    return tuple(await asyncio.gather(*(load(tag) for tag in tags)))


def _tags_payload(response: httpx.Response, base_url: str) -> dict[str, Any]:
    """Validate the /api/tags answer before any of its fields are used."""

    try:
        payload = response.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict) or not isinstance(payload.get("models", []), list):
        raise OllamaSetupError(
            f"Ollama at {display_url(base_url)} answered /api/tags with something rae cannot read. "
            "Check ollama_base_url, and any proxy in front of Ollama."
        )
    return payload


def _server_address(base_url: str) -> tuple[str, int]:
    parsed = urlparse(base_url)
    host = parsed.hostname
    if parsed.scheme != "http" or not host or parsed.path not in {"", "/"}:
        raise OllamaSetupError(f"Cannot auto-start Ollama for {display_url(base_url)!r}; use a plain local http URL.")
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise OllamaSetupError(f"Refusing to auto-start Ollama on non-loopback host {host!r}.")
    try:
        port = parsed.port or 80
    except ValueError as e:
        raise OllamaSetupError(f"Invalid Ollama URL {display_url(base_url)!r}: {e}") from e
    return host, port


def _managed_context_length(base_url: str) -> int | None:
    """Return the configured context window for RAE's live managed daemon."""

    with _PROCESS_LOCK:
        if _PROCESS is not None and _PROCESS.poll() is None and _PROCESS_URL == base_url:
            return _PROCESS_CONTEXT_LENGTH
    return None


def _start_managed_server(base_url: str) -> tuple[subprocess.Popen[bytes], bool]:
    global _ATEXIT_REGISTERED, _PROCESS, _PROCESS_CONTEXT_LENGTH, _PROCESS_URL

    with _PROCESS_LOCK:
        if _PROCESS is not None and _PROCESS.poll() is None:
            if _PROCESS_URL != base_url:
                raise OllamaSetupError(
                    f"RAE already manages Ollama at {display_url(_PROCESS_URL or '')}; it cannot also start {display_url(base_url)}."
                )
            return _PROCESS, False

        host, port = _server_address(base_url)
        executable = shutil.which("ollama")
        if executable is None:
            raise OllamaSetupError("Ollama is not running and the `ollama` command is not installed. Install it from https://ollama.com/download.")

        child_env = os.environ.copy()
        child_env["OLLAMA_HOST"] = f"{host}:{port}"
        child_env["OLLAMA_CONTEXT_LENGTH"] = str(MIN_OPENCODE_CONTEXT)
        try:
            process = subprocess.Popen(
                [executable, "serve"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=child_env,
                start_new_session=True,
            )
        except OSError as e:
            raise OllamaSetupError(f"Could not start `ollama serve`: {e}") from e

        _PROCESS = process
        _PROCESS_URL = base_url
        _PROCESS_CONTEXT_LENGTH = MIN_OPENCODE_CONTEXT
        if not _ATEXIT_REGISTERED:
            atexit.register(stop_managed_ollama_server)
            _ATEXIT_REGISTERED = True
        return process, True


async def ensure_ollama_models(*, timeout: float = _START_TIMEOUT_SECONDS) -> OllamaStatus:
    """Reuse Ollama or start an installed daemon, then return model metadata."""

    base_url = ollama_base_url()
    async with httpx.AsyncClient(base_url=base_url, timeout=2.0) as client:
        try:
            response = await request_with_retry_async(lambda: client.get("/api/tags"))
            response.raise_for_status()
            return OllamaStatus(
                base_url=base_url,
                models=await _load_models(client, base_url, _tags_payload(response, base_url)),
                allocated_context_length=_managed_context_length(base_url),
            )
        except httpx.HTTPStatusError as e:
            raise OllamaSetupError(
                f"Ollama at {display_url(base_url)} returned HTTP {e.response.status_code} for /api/tags{attempts_suffix(e.response)}."
            ) from e
        except httpx.RequestError as initial_error:
            if not ollama_auto_start():
                raise OllamaSetupError(
                    f"Ollama is not responding at {display_url(base_url)} and automatic startup is disabled. Run `ollama serve` first."
                ) from initial_error

        process, started = _start_managed_server(base_url)
        healthy = False
        try:
            deadline = time.monotonic() + timeout
            last_error: Exception | None = None
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise OllamaSetupError(f"`ollama serve` exited with status {process.returncode} before becoming healthy.")
                try:
                    response = await request_with_retry_async(lambda: client.get("/api/tags"))
                    response.raise_for_status()
                    status = OllamaStatus(
                        base_url=base_url,
                        models=await _load_models(client, base_url, _tags_payload(response, base_url)),
                        started=started,
                        allocated_context_length=_managed_context_length(base_url),
                    )
                    healthy = True
                    return status
                except httpx.HTTPStatusError as e:
                    raise OllamaSetupError(
                        f"Ollama at {display_url(base_url)} returned HTTP {e.response.status_code} for /api/tags{attempts_suffix(e.response)}."
                    ) from e
                except httpx.RequestError as e:
                    last_error = e
                    await asyncio.sleep(0.25)
            raise OllamaSetupError(f"Timed out after {timeout:.0f}s waiting for Ollama at {display_url(base_url)}.") from last_error
        finally:
            if started and not healthy:
                stop_managed_ollama_server()


async def prepare_ollama_model(model_name: str) -> OllamaProviderSetup:
    """Validate that an installed model can drive the OpenCode agent loop."""

    status = await ensure_ollama_models()
    # A name written with OpenCode's provider prefix: the installed model of that full name first, then of the rest.
    selected = next((model for model in status.models if model.name == model_name), None) or next(
        (model for model in status.models if model_name.startswith("ollama/") and model.name == model_name.removeprefix("ollama/")), None
    )
    if selected is None:
        available = ", ".join(model.name for model in status.models) or "none"
        raise OllamaSetupError(
            f"Ollama model {model_name!r} is not installed. Installed models: {available}. Pull it explicitly with `ollama pull {model_name}`."
        )
    if not selected.supports_tools:
        raise OllamaSetupError(f"Ollama model {model_name!r} does not advertise tool calling, which RAE requires.")
    if selected.context_length < MIN_OPENCODE_CONTEXT:
        raise OllamaSetupError(f"Ollama model {model_name!r} has a {selected.context_length:,}-token context; OpenCode requires at least 65,536.")
    # The model's own limit says nothing of the context Ollama runs it with: the app defaults to 4,096, and a
    # Modelfile's num_ctx wins over the context rae gives an Ollama it starts. Too small silently cuts rae's prompt.
    model_name = selected.name
    runtime = await _runtime_context_length(status.base_url, model_name)
    if runtime is not None and runtime < MIN_OPENCODE_CONTEXT:
        raise OllamaSetupError(
            f"Ollama at {display_url(status.base_url)} runs {model_name!r} with a {runtime:,}-token context; OpenCode requires at least 65,536. "
            "Set Context length to 64k or more in the Ollama app's settings, or start Ollama with OLLAMA_CONTEXT_LENGTH=65536."
        )
    return OllamaProviderSetup(status=status, model=selected, runtime_context_length=runtime)


async def _runtime_context_length(base_url: str, model_name: str) -> int | None:
    """The context Ollama loads the model with for requests that set none, as OpenCode's; None when this Ollama does
    not report it. A check that cannot be done raises: the run could be cut without anyone knowing."""

    shown = display_url(base_url)
    async with httpx.AsyncClient(base_url=base_url, timeout=_LOAD_TIMEOUT_SECONDS) as client:
        try:
            # An empty prompt only loads the model.
            loading = await request_with_retry_async(lambda: client.post("/api/generate", json={"model": model_name, "prompt": ""}))
        except httpx.TimeoutException as e:
            raise OllamaSetupError(
                f"Ollama at {shown} did not load {model_name!r} within {_LOAD_TIMEOUT_SECONDS:.0f}s: "
                f"load it once with `ollama run {model_name}`, then retry."
            ) from e
        except httpx.RequestError as e:
            raise OllamaSetupError(f"Ollama at {shown} could not be reached to load {model_name!r}: {e or type(e).__name__}.") from e
        if loading.status_code >= 400:
            try:
                body = loading.json()
            except ValueError:
                body = None
            reason = str(body.get("error") or "") if isinstance(body, dict) else ""
            raise OllamaSetupError(f"Ollama could not load {model_name!r}: {reason or f'HTTP {loading.status_code}'}{attempts_suffix(loading)}.")
        running = await _running_models(client, shown, model_name)
    entry = next((e for e in running if isinstance(e, dict) and model_name in (e.get("name"), e.get("model"))), None)
    if entry is None:
        raise OllamaSetupError(
            f"Ollama at {shown} loaded {model_name!r} but does not list it in /api/ps, so rae cannot check the context it "
            "runs it with. With OLLAMA_KEEP_ALIVE=0 Ollama unloads a model at once: give it a few minutes."
        )
    try:
        context = int(entry["context_length"])
    except (KeyError, TypeError, ValueError):
        return None  # an Ollama that does not report it
    return context if context > 0 else None


async def _running_models(client: httpx.AsyncClient, shown: str, model_name: str) -> list[Any]:
    """Ollama's /api/ps list, asked again for a while when it fails in a way that may pass."""
    deadline = time.monotonic() + _PROBE_RETRY_SECONDS
    while True:
        try:
            response = await client.get("/api/ps", timeout=10.0)
            status = response.status_code
            failure, passing = (None, False) if status < 400 else (f"HTTP {status}", status in (408, 425, 429) or status >= 500)
        except httpx.RequestError as e:
            failure, passing = str(e) or type(e).__name__, True
        if failure is None:
            try:
                payload = response.json()
            except ValueError:
                payload = None
            models = payload.get("models") if isinstance(payload, dict) else None
            if isinstance(models, list):
                return models
            raise OllamaSetupError(
                f"Ollama at {shown} answered /api/ps with something rae cannot read, so it cannot check the context it runs "
                f"{model_name!r} with. Check ollama_base_url, and any proxy in front of Ollama."
            )
        if not passing or time.monotonic() >= deadline:
            raise OllamaSetupError(f"Ollama at {shown} could not say which context it runs {model_name!r} with ({failure} from /api/ps).")
        await asyncio.sleep(0.25)


def opencode_ollama_env(setup: OllamaProviderSetup) -> dict[str, str]:
    """Inline OpenCode config, merged into the user's: the Ollama rae checked, and the context rae gave an Ollama it
    started or that Ollama runs the model with, both smaller than what the models report.

    The address is always given, so that an ``ollama`` provider in the user's own config cannot send the run to
    another server offering a model of the same name.
    """

    settings = {"baseURL": f"{setup.status.base_url}/v1"}
    # A model can carry its own address too, which would win over the provider's.
    limits: dict[str, Any] = {model.name: {"settings": dict(settings)} for model in setup.status.compatible_models}
    limits.setdefault(setup.model.name, {"settings": dict(settings)})
    if setup.status.allocated_context_length is not None:
        for model in setup.status.compatible_models:
            context_length = min(model.context_length, setup.status.allocated_context_length)
            limits[model.name]["limit"] = {"context": context_length, "output": min(context_length, 8192)}
    if setup.runtime_context_length is not None:
        # OpenCode plans for the model's own limit unless told the smaller one Ollama really gives it.
        context_length = min(setup.model.context_length, setup.runtime_context_length)
        limits[setup.model.name]["limit"] = {"context": context_length, "output": min(context_length, 8192)}

    raw = os.environ.get("OPENCODE_CONFIG_CONTENT", "").strip()
    try:
        config = json.loads(raw) if raw else {}
    except json.JSONDecodeError as e:
        raise OllamaSetupError(f"OPENCODE_CONFIG_CONTENT is not valid JSON: {e}") from e
    if not isinstance(config, dict):
        raise OllamaSetupError("OPENCODE_CONFIG_CONTENT must contain a JSON object.")
    providers = config.setdefault("providers", {})
    if not isinstance(providers, dict):
        raise OllamaSetupError("OPENCODE_CONFIG_CONTENT field 'providers' must be a JSON object.")
    ollama = providers.setdefault("ollama", {})
    if not isinstance(ollama, dict):
        raise OllamaSetupError("OPENCODE_CONFIG_CONTENT field 'providers.ollama' must be a JSON object.")
    for field, values in (("settings", settings), ("models", limits)):
        if not values:
            continue
        current = ollama.setdefault(field, {})
        if not isinstance(current, dict):
            raise OllamaSetupError(f"OPENCODE_CONFIG_CONTENT field 'providers.ollama.{field}' must be a JSON object.")
        _merge(current, values)
    return {"OPENCODE_CONFIG_CONTENT": json.dumps(config, separators=(",", ":"), sort_keys=True)}


def _merge(mine: dict[str, Any], rae: dict[str, Any]) -> None:
    """Puts rae's settings into the user's, keeping everything of theirs that rae does not set."""
    for key, value in rae.items():
        current = mine.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            _merge(current, value)
        else:
            mine[key] = value


async def validate_opencode_ollama_provider(
    client: httpx.AsyncClient,
    model_name: str,
    location: dict[str, str] | None = None,
    *,
    wait: float = 15.0,
    base_url: str | None = None,
) -> None:
    """Waits for OpenCode to have found the selected Ollama model, which it does every so often, and checks that it
    sends it to the Ollama rae checked: a server rae did not start may be configured for another one."""

    from ..opencode.catalog import get_opencode_model_catalog

    checked = (base_url or ollama_base_url()).rstrip("/")
    deadline = time.monotonic() + wait
    while True:
        catalog = await get_opencode_model_catalog(client, location, wait=0)
        ollama = next((p for p in catalog["providers"] if p.get("id") == "ollama"), None)
        model = (ollama or {}).get("models", {}).get(model_name)
        # A model named in config is listed before OpenCode has found how to reach it.
        if isinstance(model, dict) and model.get("package"):
            settings = model.get("settings")
            address = str(settings.get("baseURL") or "") if isinstance(settings, dict) else ""
            if address and address.rstrip("/").removesuffix("/v1") != checked:
                raise OllamaSetupError(
                    f"OpenCode sends ollama/{model_name} to {display_url(address)}, not to the Ollama rae checked at {display_url(checked)}. "
                    "Stop that OpenCode server so rae can start its own, or set ollama_base_url to that Ollama."
                )
            return
        if time.monotonic() >= deadline:
            raise OllamaSetupError(
                f"OpenCode does not list ollama/{model_name}. Check that OpenCode reaches Ollama at "
                f"{display_url(checked)}, or stop the OpenCode server so rae can start one that does."
            )
        await asyncio.sleep(1.0)


def stop_managed_ollama_server() -> None:
    """Stop the Ollama child process started by RAE, if any."""

    global _PROCESS, _PROCESS_CONTEXT_LENGTH, _PROCESS_URL

    with _PROCESS_LOCK:
        process = _PROCESS
        _PROCESS = None
        _PROCESS_URL = None
        _PROCESS_CONTEXT_LENGTH = None

    if process is None or process.poll() is not None:
        return
    try:
        process.terminate()
    except OSError:
        return
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=3)
