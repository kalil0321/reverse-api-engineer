"""``--sandbox``: whether this process's runs are held in one, and why a run cannot be.

What a held agent may touch is in confines.py, and how it is held in claude/sandbox.py and opencode/sandbox.py. A run
that asks for one and cannot have it does not start: it never runs with less.
"""

from __future__ import annotations

import ipaddress
import platform
import shutil
from typing import Any
from urllib.parse import urlsplit

LANGUAGES = ("python", "javascript", "php", "ruby", "c")
"""Those whose clients reach a site through the sandbox's proxy. Go, Java and .NET do not, and TypeScript's runner needs
a socket the sandbox refuses."""

_chosen = False


def choose(on: bool) -> None:
    """Holds this process's runs in a sandbox, or goes back to the setting."""
    global _chosen
    _chosen = on


def wanted(config: Any, resume: dict[str, Any] | None = None) -> bool:
    """From ``--sandbox``, the ``sandbox`` setting, or the run being reopened: any of them turns it on."""
    return _chosen or config.get("sandbox", False) not in (False, None) or ((resume or {}).get("sdk_session") or {}).get("sandbox") is True


def _missing_programs(sdk: str = "claude") -> str | None:
    """What this machine lacks: macOS has its own sandbox, Linux needs some programs, Windows has none."""
    system = platform.system()
    if system == "Windows":
        return "--sandbox does not work on Windows; use WSL"
    if system == "Darwin":
        return None
    needed = {"bwrap": "bubblewrap", "socat": "socat", **({"rg": "ripgrep"} if sdk == "opencode" else {})}
    missing = [name for name in needed if shutil.which(name) is None]
    return f"--sandbox needs {' and '.join(missing)}: install {' and '.join(needed[name] for name in missing)}" if missing else None


def _refused(message: str, kind: str = "misuse") -> dict[str, Any]:
    return {"error": message, "error_kind": kind, "error_reported": True}


def language_refusal(language: str) -> dict[str, Any] | None:
    """The error of a run whose agent could not test the client it writes."""
    if language in LANGUAGES:
        return None
    return _refused(f"--sandbox does not work with {language} clients, which cannot run in it; use one of {', '.join(LANGUAGES)}")


def site_refusal(url: str | None) -> dict[str, Any] | None:
    """The error of a run that starts at an address the sandbox's proxy does not serve."""
    raw = url or ""
    head = raw.split("#", 1)[0].split("?", 1)[0]
    candidates = (raw, head.replace("\\", "/")) if "\\" in head else (raw,)
    for candidate in candidates:
        try:
            host = (urlsplit(candidate).hostname or "").rstrip(".").lower()
        except ValueError:
            continue
        if not host:
            continue
        try:
            near = not ipaddress.ip_address(host).is_global
        except ValueError:
            near = host == "localhost" or host.endswith(".localhost")
        if near:
            return _refused(f"--sandbox does not reach {host}, which is on this machine or its network")
    return None


def refusal(
    sdk: str,
    provider: str | None = None,
    *,
    own_chrome: bool = False,
    resume: dict[str, Any] | None = None,
    language: str | None = None,
    url: str | None = None,
) -> dict[str, Any] | None:
    """The error of a run that cannot be held in a sandbox; None when it may start. ``own_chrome`` is a run that
    drives the user's Chrome, with everything it is signed in to; ``language`` is the client's, when it is known."""
    from .registry import SDKS

    if not SDKS[sdk].sandboxes:
        able = " or ".join(name for name, other in SDKS.items() if other.sandboxes)
        return _refused(f"--sandbox does not work with sdk {sdk}; use {able}, or drop it")
    if provider == "agent-browser":
        return _refused("--sandbox does not work with agent-browser, whose browser starts from the agent's shell; set agent_provider to auto")
    if own_chrome:
        return _refused("--sandbox does not drive your own Chrome; add --headless, or set agent_provider to auto")
    if resume and not (resume.get("sdk_session") or {}).get("sandbox"):
        return _refused("this run did not start in a sandbox, so it cannot be reopened in one; start a new run")
    if refused := (language_refusal(language) if language else None) or site_refusal(url):
        return refused
    missing = _missing_programs(sdk)
    return _refused(missing, "config_invalid") if missing else None


def agent_refusal(config: Any, *, headless: bool, url: str | None = None) -> dict[str, Any] | None:
    """``refusal`` of a new agent run with these settings; None too when no sandbox is wanted."""
    from .registry import sdk_for

    if not wanted(config):
        return None
    provider = config.get("agent_provider", "chrome-mcp")
    return refusal(
        sdk_for(config.get("sdk", "claude")).name,
        provider,
        own_chrome=provider == "chrome-mcp" and not headless,
        language=config.get("output_language", "python"),
        url=url,
    )
