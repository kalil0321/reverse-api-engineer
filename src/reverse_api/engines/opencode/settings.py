"""How rae is set to reach OpenCode: the server's address, the pinned release, whether to start it."""

from __future__ import annotations

import os
from typing import Any

from ...config import seconds_setting
from ...paths import get_config_path
from .urls import _remember_credentials

DEFAULT_OPENCODE_BASE_URL = "http://127.0.0.1:4096"
DEFAULT_OPENCODE_PACKAGE = "@opencode/cli@2.6.6"  # an exact version, as for every npx package rae runs
TESTED_OPENCODE_VERSION = (2, 6, 6)
OPENCODE_USERNAME = "opencode"  # the only user OpenCode 2 accepts


class OpenCodeSetupError(RuntimeError):
    """Raised when a local OpenCode server cannot be prepared."""


class OpenCodeAuthError(OpenCodeSetupError):
    """The server wants a password rae does not have."""


def _config_manager_snapshot() -> dict[str, Any]:
    """Load config defaults merged with the user's RAE config."""

    try:
        from ...config import ConfigManager

        return ConfigManager(get_config_path(), warn=False).config.copy()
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

    return seconds_setting("RAE_OPENCODE_SILENCE_LIMIT", lambda: _config_manager_snapshot().get("opencode_silence_limit"), default)
