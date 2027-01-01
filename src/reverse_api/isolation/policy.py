"""Isolated runs (#223): one switch for work on sensitive sites.

Under it, a run's traffic is analyzed by a local model only, nothing the agent could run is started, and raw captures
are not kept. A kind of run that rae cannot hold to all of that is refused before it starts, never run with less.
The switch is the ``isolated`` setting, ``RAE_ISOLATED=1`` or ``--isolated``: any of them turns it on, none turns it off.

The policy is read when a run starts, from the settings file as it is then. A session opened before isolation was
turned on is not isolated: its later runs are refused, and the conversation it has open should be closed.
"""

from __future__ import annotations

import ipaddress
import os
import re
import threading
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
    "run": "a generated client",
    "check": "a client check",
}
SUPPORTED: frozenset[str] = frozenset({"engineer"})
"""The kinds of run that hold to the policy end to end. A kind joins only with its own tests of the guarantees.
Engineering runs on a local Ollama model from the run's traffic reduced to its structure (engineer.py)."""


class Settings(Protocol):
    def get(self, key: str, default: Any = None) -> Any: ...


class IsolationError(Exception):
    """A run the policy refuses, or settings that leave the policy unknown. The message is for the user and repeats
    no URL, prompt or credential it was given."""


@dataclass(frozen=True)
class Policy:
    enabled: bool
    allowed_origins: tuple[str, ...] = ()
    model: str | None = None
    """The local Ollama model that analyzes the traffic."""
    switched_on_by: str | None = None

    def summary(self, model: str | None = None) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "switched_on_by": self.switched_on_by,
            "allowed_origins": list(self.allowed_origins),
            "model": model or self.model,
        }


def _host(host: str, bracketed: bool) -> str:
    if bracketed:
        if "%" in host:
            raise ValueError("an IPv6 address with a zone names a link, not a site")
        try:
            ip6 = ipaddress.IPv6Address(host)
        except ValueError as e:
            raise ValueError("its brackets hold no IPv6 address") from e
        return f"[{ip6.compressed}]"
    if not host or "*" in host or "%" in host or host.endswith("."):
        raise ValueError("it names no single host")
    labels = host.split(".")
    if labels[-1].isdigit() or labels[-1].lower().startswith("0x"):
        # Browsers read 127.1, 2130706433 and 0x7f000001 as 127.0.0.1: only the dotted form is accepted.
        try:
            ip4 = ipaddress.IPv4Address(host)
        except ValueError as e:
            raise ValueError("an IP address must be written as four decimal numbers") from e
        if str(ip4) != host:
            raise ValueError("an IP address must be written as four decimal numbers")
        return host
    import idna

    try:
        ascii_host = idna.encode(host, uts46=True, transitional=False, std3_rules=True).decode("ascii")
    except idna.IDNAError as e:
        raise ValueError("its host is not a valid name") from e
    return ascii_host.lower()


def _origin(text: str, *, whole: bool) -> str:
    """``scheme://host[:port]``, the default port left out. ``whole`` refuses anything after the origin but a ``/``."""
    if re.search(r"[\x00-\x1f\x7f]", text):
        raise ValueError("it holds control characters")
    text = text.strip(" ")
    if re.search(r"\s|\\", text):
        raise ValueError("it holds whitespace or a backslash")
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https"):
        raise ValueError("it must start with https:// or http://")
    netloc = parts.netloc
    if "@" in netloc:
        raise ValueError("it carries credentials")
    if netloc.startswith("["):
        end = netloc.find("]")
        if end < 0:
            raise ValueError("its brackets hold no IPv6 address")
        host, rest, bracketed = netloc[1:end], netloc[end + 1 :], True
        if rest and not rest.startswith(":"):
            raise ValueError("its brackets hold no IPv6 address")
        port_text = rest[1:] if rest else None
    else:
        host, colon, after = netloc.partition(":")
        bracketed, port_text = False, after if colon else None
    port: int | None = None
    if port_text is not None:
        if not (port_text.isascii() and port_text.isdigit() and 0 < int(port_text) < 65536):
            raise ValueError("its port is not a number from 1 to 65535")
        port = int(port_text)
    canonical_host = _host(host, bracketed)
    if whole and (parts.path not in ("", "/") or parts.query or parts.fragment or text.endswith(("?", "#"))):
        raise ValueError("an origin has no path, query or fragment")
    default = 443 if parts.scheme == "https" else 80
    return f"{parts.scheme}://{canonical_host}" + (f":{port}" if port is not None and port != default else "")


def origin_of(url: str) -> str:
    """The origin a start URL belongs to."""
    try:
        return _origin(url, whole=False)
    except ValueError as e:
        raise IsolationError(f"isolated: the start URL has no usable origin ({e})") from e


def local_endpoint(url: object) -> str:
    """The origin of an address on this machine. Raises ValueError, with a reason that repeats nothing of the address."""
    if not isinstance(url, str):
        raise ValueError("it is not an address")
    origin = _origin(url, whole=True)
    host = (urlsplit(origin).hostname or "").strip("[]")
    if host == "localhost":
        return origin
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise ValueError("it is not on this machine")
    return origin


def is_cloud_model(model: str) -> bool:
    """Ollama serves its cloud models through the local API: their name ends in ``-cloud``, or their tag is ``cloud``
    or ends in ``-cloud``."""
    ref = model.strip().lower().partition("@")[0]
    last = ref.rsplit("/", 1)[-1]
    repo, _, tag = last.partition(":")
    return tag == "cloud" or tag.endswith("-cloud") or repo.endswith("-cloud")


def resolve(config: Settings, *, flag: bool = False, environ: Mapping[str, str] | None = None) -> Policy:
    """The policy these settings, this environment and ``--isolated`` make. Raises IsolationError when it cannot be known."""
    env = os.environ if environ is None else environ
    unknown = getattr(config, "isolation_unknown", None)
    if isinstance(unknown, str) and unknown:
        raise IsolationError(unknown)
    reasons: list[str] = []
    missing = object()
    setting = config.get("isolated", missing)
    if setting is not missing and not isinstance(setting, bool):
        raise IsolationError("isolated: the isolated setting must be true or false")
    if setting is True:
        reasons.append("the isolated setting")
    raw = env.get(ENV)
    if raw is not None:
        value = raw.strip().lower()
        if value in _ON:
            reasons.append(ENV)
        elif value not in _OFF:
            raise IsolationError(f"isolated: {ENV} must be 1 or 0")
    if flag:
        reasons.append("--isolated")
    if not reasons:
        return Policy(False)

    listed = config.get("allowed_origins", missing)
    if listed is missing:
        listed = []
    if not isinstance(listed, list):
        raise IsolationError('isolated: allowed_origins must be a list of origins such as "https://app.example.com"')
    origins: list[str] = []
    for number, entry in enumerate(listed, 1):
        try:
            if not isinstance(entry, str):
                raise ValueError("it is not text")
            origin = _origin(entry, whole=True)
        except ValueError as e:
            raise IsolationError(f"isolated: allowed_origins entry {number} is not an origin ({e})") from e
        if origin not in origins:
            origins.append(origin)
    model = config.get("isolated_model", None)
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise IsolationError("isolated: isolated_model must name a model of your local Ollama")
    return Policy(True, tuple(origins), model.strip() if isinstance(model, str) else None, reasons[0])


_lock = threading.Lock()
_active: Policy | None = None
_flagged = False


def current(flag: bool = False) -> Policy:
    """The policy for this process, from the settings file as it is now. Once on, it stays as it was: settings changed
    later cannot weaken it, and --isolated, once given, holds even when the settings it needs are wrong."""
    global _active, _flagged
    with _lock:
        if _active is not None and _active.enabled:
            return _active
        _flagged = _flagged or flag
        from ..config import ConfigManager
        from ..paths import get_config_path

        policy = resolve(ConfigManager(get_config_path(), warn=False), flag=_flagged)
        _active = policy
        return policy


def require(kind: str, *, flag: bool = False) -> Policy:
    """The policy for a run of ``kind``. Raises IsolationError when the run must not start."""
    policy = current(flag)
    if policy.enabled and kind not in SUPPORTED:
        raise IsolationError(f"isolated: rae cannot run {KINDS[kind]} in isolation yet, so it does not start")
    return policy


def checks(policy: Policy, kind: str, *, url: str | None = None, model: str | None = None) -> list[dict[str, str]]:
    """What --dry-run reports for an isolated run of ``kind``. Each check is ok or error: a restriction never only warns."""
    found = [{"name": "isolated", "status": "ok", "message": f"on, by {policy.switched_on_by}"}]
    if kind == "agent":
        found.append(_origins_check(policy, url))
    found.append(_model_check(model or policy.model))
    if kind in SUPPORTED:
        found.append({"name": f"isolated:{kind}", "status": "ok", "message": f"{KINDS[kind]} holds to the policy"})
    else:
        found.append({"name": f"isolated:{kind}", "status": "error", "message": f"rae cannot run {KINDS[kind]} in isolation yet"})
    return found


def allowed_origins(policy: Policy, url: str | None) -> tuple[str, ...]:
    """The origins an isolated capture may reach: the listed ones, else the start URL's alone."""
    if policy.allowed_origins:
        if url is not None and origin_of(url) not in policy.allowed_origins:
            raise IsolationError("isolated: the start URL's origin is not in allowed_origins")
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


def _model_check(model: str | None) -> dict[str, str]:
    if not model:
        return {
            "name": "isolated:model",
            "status": "error",
            "message": "set isolated_model to a model of your local Ollama, such as qwen3-coder:30b",
        }
    if is_cloud_model(model):
        return {"name": "isolated:model", "status": "error", "message": "an Ollama cloud model runs off this machine"}
    from ..engines.ollama.runtime import ollama_base_url

    try:
        endpoint = local_endpoint(ollama_base_url())
    except ValueError as e:
        return {"name": "isolated:model", "status": "error", "message": f"ollama_base_url must be an http address on this machine ({e})"}
    return {"name": "isolated:model", "status": "ok", "message": f"{model} on {endpoint}"}
