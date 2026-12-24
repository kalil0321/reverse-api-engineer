"""The Node side of the Cursor engine: where it is, its version check and its install."""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from pathlib import Path

from ...system.processes import resolve_windows_command

BRIDGE_DIR = Path(__file__).resolve().parents[2] / "bridges" / "cursor"

BRIDGE_SCRIPT = BRIDGE_DIR / "run.mjs"

_BRIDGE_LOCKFILE = BRIDGE_DIR / "package-lock.json"

_SDK_MARKER = BRIDGE_DIR / "node_modules" / "@cursor" / "sdk"

_BRIDGE_INSTALL_STAMP = BRIDGE_DIR / "node_modules" / ".rae-package-lock.sha256"

_MIN_CURSOR_NODE_VERSION = (22, 13, 0)


def _bridge_lock_digest() -> str:
    return hashlib.sha256(_BRIDGE_LOCKFILE.read_bytes()).hexdigest()


def _cursor_node_version_error() -> str | None:
    node = shutil.which("node")
    if not node:
        return "node not found in PATH (Cursor SDK requires Node.js 22.13+)"
    try:
        result = subprocess.run(
            [node, "--version"],
            check=True,
            timeout=10,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        return f"failed to check Node.js version (Cursor SDK requires Node.js 22.13+): {e}"
    raw_version = result.stdout.strip()
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?", raw_version)
    if not match:
        return f"could not parse Node.js version {raw_version!r} (Cursor SDK requires Node.js 22.13+)"
    version = tuple(int(part) for part in match.groups())
    if version < _MIN_CURSOR_NODE_VERSION:
        return f"Cursor SDK requires Node.js 22.13+; found Node.js {raw_version.lstrip('v')}"
    return None


def ensure_cursor_bridge_deps() -> str | None:
    """Install npm dependencies for the bridge if missing. Returns error message or None."""
    if not BRIDGE_SCRIPT.is_file():
        return "cursor bridge script missing (package incomplete)"
    if node_error := _cursor_node_version_error():
        return node_error
    try:
        lock_digest = _bridge_lock_digest()
    except OSError as e:
        return f"cursor bridge package-lock.json unavailable: {e}"
    if _SDK_MARKER.is_dir():
        try:
            if _BRIDGE_INSTALL_STAMP.read_text(encoding="utf-8").strip() == lock_digest:
                return None
        except OSError:
            pass
    npm = shutil.which("npm")
    if not npm:
        return "npm not found in PATH (required to install @cursor/sdk for sdk=cursor)"
    try:
        subprocess.run(
            resolve_windows_command([npm, "install", "--no-fund", "--no-audit"]),
            cwd=str(BRIDGE_DIR),
            check=True,
            timeout=600,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.CalledProcessError as e:
        tail = (e.stderr or e.stdout or "")[-2000:]
        return f"npm install in bridges/cursor failed: {tail or e}"
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        return f"npm install in bridges/cursor failed: {e}"
    if not _SDK_MARKER.is_dir():
        return "@cursor/sdk did not install under bridges/cursor/node_modules"
    try:
        _BRIDGE_INSTALL_STAMP.write_text(f"{_bridge_lock_digest()}\n", encoding="utf-8")
    except OSError as e:
        return f"failed to record cursor bridge dependency state: {e}"
    return None
