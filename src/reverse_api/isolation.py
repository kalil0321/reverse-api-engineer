"""Isolated runs (#223): one switch for work on sensitive sites.

Under it, a run's traffic is analyzed by a local model only, nothing the agent could run is started, and raw captures
are not kept. A kind of run that rae cannot hold to all of that is refused before it starts, never run with less.
The switch is the ``isolated`` setting, ``RAE_ISOLATED=1`` or ``--isolated``: any of them turns it on, none turns it off.
"""

from __future__ import annotations

import ipaddress
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

ENV = "RAE_ISOLATED"
_ON = {"1", "true", "yes", "on"}
_OFF = {"", "0", "false", "no", "off"}

# What each kind of run is called in a refusal.
KINDS = {
    "agent": "agent capture",
    "manual": "manual capture",
    "engineer": "engineering",
    "resume": "a resumed run",
    "session": "the interactive session",
}
SUPPORTED: frozenset[str] = frozenset()
"""The kinds of run that hold to the policy end to end. A kind joins only with its own tests of the guarantees."""


class Settings(Protocol):
    def get(self, key: str, default: Any = None) -> Any: ...


class IsolationError(Exception):
    """A run the policy refuses, or settings that leave the policy unknown. The message is for the user."""


@dataclass(frozen=True)
class Policy:
    enabled: bool
    allowed_origins: tuple[str, ...] = ()
    model: str | None = None
    """The local Ollama model that analyzes the traffic."""
    switched_on_by: str | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "switched_on_by": self.switched_on_by,
            "allowed_origins": list(self.allowed_origins),
            "model": self.model,
        }


def _host(host: str) -> str:
    if not host or "*" in host or "%" in host:
        raise ValueError("it names no single host")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return f"[{ip.compressed}]" if ip.version == 6 else ip.compressed
    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
    except UnicodeError as e:
        raise ValueError("its host is not a valid name") from e
    labels = ascii_host.split(".")
    if not all(labels) or not all(label.replace("-", "").isalnum() and not label.startswith("-") for label in labels):
        raise ValueError("its host is not a valid name")
    return ascii_host


def _origin(text: str, *, whole: bool) -> str:
    """``scheme://host[:port]``, the default port left out. ``whole`` refuses anything after the origin but a ``/``."""
    try:
        parts = urlsplit(text.strip())
        port = parts.port
    except ValueError as e:
        raise ValueError(str(e)) from e
    if parts.scheme not in ("http", "https"):
        raise ValueError("it must start with https:// or http://")
    if "@" in parts.netloc:
        raise ValueError("it carries credentials")
    host = _host((parts.hostname or "").rstrip("."))
    if whole and (parts.path not in ("", "/") or parts.query or parts.fragment or text.strip().endswith(("?", "#"))):
        raise ValueError("an origin has no path, query or fragment")
    default = 443 if parts.scheme == "https" else 80
    return f"{parts.scheme}://{host}" + (f":{port}" if port is not None and port != default else "")


def origin_of(url: str) -> str:
    """The origin a start URL belongs to."""
    try:
        return _origin(url, whole=False)
    except ValueError as e:
        raise IsolationError(f"isolated: the URL {url!r} has no usable origin: {e}") from e


def is_loopback_url(url: object) -> bool:
    if not isinstance(url, str):
        return False
    try:
        host = (urlsplit(url).hostname or "").rstrip(".")
    except ValueError:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def resolve(config: Settings, *, flag: bool = False, environ: Mapping[str, str] | None = None) -> Policy:
    """The policy these settings, this environment and ``--isolated`` make. Raises IsolationError when it cannot be known."""
    env = os.environ if environ is None else environ
    unknown = getattr(config, "isolation_unknown", None)
    if isinstance(unknown, str) and unknown:
        raise IsolationError(unknown)
    reasons: list[str] = []
    setting = config.get("isolated", False)
    if setting is not None and not isinstance(setting, bool):
        raise IsolationError(f"isolated: the isolated setting must be true or false, not {setting!r}")
    if setting:
        reasons.append("the isolated setting")
    raw = env.get(ENV)
    if raw is not None:
        value = raw.strip().lower()
        if value in _ON:
            reasons.append(ENV)
        elif value not in _OFF:
            raise IsolationError(f"isolated: {ENV} must be 1 or 0, not {raw!r}")
    if flag:
        reasons.append("--isolated")
    if not reasons:
        return Policy(False)

    listed = config.get("allowed_origins")
    if listed is None:
        listed = []
    if not isinstance(listed, list):
        raise IsolationError("isolated: allowed_origins must be a list of origins such as \"https://app.example.com\"")
    origins: list[str] = []
    for entry in listed:
        if not isinstance(entry, str):
            raise IsolationError(f"isolated: allowed_origins holds {entry!r}, which is not an origin")
        try:
            origin = _origin(entry, whole=True)
        except ValueError as e:
            raise IsolationError(f"isolated: allowed_origins holds {entry!r}, which is not an origin: {e}") from e
        if origin not in origins:
            origins.append(origin)
    model = config.get("isolated_model")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise IsolationError(f"isolated: isolated_model must name a model of your local Ollama, not {model!r}")
    return Policy(True, tuple(origins), model.strip() if isinstance(model, str) else None, reasons[0])


_active: Policy | None = None


def current(flag: bool = False) -> Policy:
    """The policy for this process. Once on, it stays as it was: settings changed later cannot weaken it."""
    global _active
    if _active is not None and _active.enabled:
        return _active
    from . import context

    _active = resolve(context.config_manager, flag=flag)
    return _active


def require(kind: str, *, flag: bool = False) -> Policy:
    """The policy for a run of ``kind``. Raises IsolationError when the run must not start."""
    policy = current(flag)
    if policy.enabled and kind not in SUPPORTED:
        raise IsolationError(f"isolated: rae cannot run {KINDS[kind]} in isolation yet, so it does not start")
    return policy


def checks(policy: Policy, kind: str, *, url: str | None = None) -> list[dict[str, str]]:
    """What --dry-run reports for an isolated run of ``kind``. Each check is ok or error: a restriction never only warns."""
    found = [{"name": "isolated", "status": "ok", "message": f"on, by {policy.switched_on_by}"}]
    if kind == "agent":
        found.append(_origins_check(policy, url))
    found.append(_model_check(policy))
    if kind in SUPPORTED:
        found.append({"name": f"isolated:{kind}", "status": "ok", "message": f"{KINDS[kind]} holds to the policy"})
    else:
        found.append({"name": f"isolated:{kind}", "status": "error", "message": f"rae cannot run {KINDS[kind]} in isolation yet"})
    return found


def allowed_origins(policy: Policy, url: str | None) -> tuple[str, ...]:
    """The origins an isolated capture may reach: the listed ones, else the start URL's alone."""
    if policy.allowed_origins:
        if url is not None and origin_of(url) not in policy.allowed_origins:
            raise IsolationError(f"isolated: {origin_of(url)} is not in allowed_origins")
        return policy.allowed_origins
    if url is None:
        raise IsolationError("isolated: a capture needs --url, or allowed_origins in the settings")
    return (origin_of(url),)


def _origins_check(policy: Policy, url: str | None) -> dict[str, str]:
    try:
        origins = allowed_origins(policy, url)
    except IsolationError as e:
        return {"name": "isolated:origins", "status": "error", "message": str(e).removeprefix("isolated: ")}
    return {"name": "isolated:origins", "status": "ok", "message": ", ".join(origins)}


def _model_check(policy: Policy) -> dict[str, str]:
    if not policy.model:
        return {
            "name": "isolated:model",
            "status": "error",
            "message": "set isolated_model to a model of your local Ollama, such as qwen3-coder:30b",
        }
    from .ollama_runtime import ollama_base_url

    base_url = ollama_base_url()
    if not is_loopback_url(base_url):
        return {"name": "isolated:model", "status": "error", "message": f"ollama_base_url must be on this machine, not {base_url}"}
    return {"name": "isolated:model", "status": "ok", "message": f"{policy.model} on {base_url}"}
