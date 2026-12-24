"""``--sandbox``: whether this process's runs are held in one, and why a run cannot be.

What the sandbox does is each engine's own, see claude/sandbox.py. A run that asks for one and cannot have it does
not start: it never runs with less.
"""

from __future__ import annotations

import platform
import shutil
from typing import Any

_chosen = False


def choose(on: bool) -> None:
    """Holds this process's runs in a sandbox, or goes back to the setting."""
    global _chosen
    _chosen = on


def wanted(config: Any, resume: dict[str, Any] | None = None) -> bool:
    """From ``--sandbox``, the ``sandbox`` setting, or the run being reopened: any of them turns it on."""
    return _chosen or config.get("sandbox", False) not in (False, None) or ((resume or {}).get("sdk_session") or {}).get("sandbox") is True


def _missing_programs() -> str | None:
    """What this machine lacks: macOS has its own sandbox, Linux needs two programs, Windows has none."""
    system = platform.system()
    if system == "Windows":
        return "--sandbox does not work on Windows; use WSL"
    if system == "Darwin":
        return None
    missing = [name for name in ("bwrap", "socat") if shutil.which(name) is None]
    return f"--sandbox needs {' and '.join(missing)}: install bubblewrap and socat" if missing else None


def refusal(
    sdk: str, provider: str | None = None, *, own_chrome: bool = False, resume: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """The error of a run that cannot be held in a sandbox; None when it may start. ``own_chrome`` is a run that
    drives the user's Chrome, with everything it is signed in to."""
    from .registry import SDKS

    message: str | None
    kind = "misuse"
    if not SDKS[sdk].sandboxes:
        able = " or ".join(name for name, other in SDKS.items() if other.sandboxes)
        message = f"--sandbox does not work with sdk {sdk}; use {able}, or drop it"
    elif provider == "agent-browser":
        message = "--sandbox does not work with agent-browser, whose browser starts from the agent's shell; set agent_provider to auto"
    elif own_chrome:
        message = "--sandbox does not drive your own Chrome; add --headless, or set agent_provider to auto"
    elif resume and not (resume.get("sdk_session") or {}).get("sandbox"):
        message = "this run did not start in a sandbox, so it cannot be reopened in one; start a new run"
    else:
        message, kind = _missing_programs(), "config_invalid"
    return {"error": message, "error_kind": kind, "error_reported": True} if message else None


def agent_refusal(config: Any, *, headless: bool) -> dict[str, Any] | None:
    """``refusal`` of a new agent run with these settings; None too when no sandbox is wanted."""
    from .registry import sdk_for

    if not wanted(config):
        return None
    provider = config.get("agent_provider", "chrome-mcp")
    return refusal(sdk_for(config.get("sdk", "claude")).name, provider, own_chrome=provider == "chrome-mcp" and not headless)
