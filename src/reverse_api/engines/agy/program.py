"""Where the agy command is, and what to say when it is missing."""

from __future__ import annotations

import os
import shutil

# An agy build outside PATH is picked from here.
AGY_BIN_ENV = "RAE_AGY_BIN"

INSTALL_HINT = "Install the Antigravity CLI and sign in with `agy login`"


def missing_agy_message() -> str:
    return f"The agy CLI was not found. {INSTALL_HINT}, or point {AGY_BIN_ENV} at the binary."


def agy_binary() -> str | None:
    """The `agy` CLI to run: RAE_AGY_BIN when set, otherwise PATH."""
    override = os.environ.get(AGY_BIN_ENV)
    if override:
        resolved = shutil.which(override)
        if not resolved and os.path.isfile(override) and os.access(override, os.X_OK):
            resolved = override
    else:
        resolved = shutil.which("agy")
    # The run changes directory, so a relative path would stop resolving.
    return os.path.abspath(resolved) if resolved else None
