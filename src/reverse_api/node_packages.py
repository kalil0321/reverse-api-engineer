"""The npm packages rae starts, such as the browser MCP servers: from a copy of their own, without npx.

npx spends most of a second resolving a package before it starts it, on every run. An exact version is installed
once under rae's data directory and started with node; anything else, or any failure, goes through npx as before.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .runtime_commands import resolve_windows_command
from .utils import get_app_dir

_EXACT = re.compile(r"^(?P<name>(?:@[a-z0-9][\w.-]*/)?[a-z0-9][\w.-]*)@(?P<version>\d+\.\d+\.\d+(?:[-+][\w.-]+)?)$")
INSTALL_TIMEOUT = 300.0


def npx_command(spec: str, args: list[str]) -> list[str]:
    return ["npx", "-y", spec, *args]


def node_command(spec: str, args: list[str]) -> list[str]:
    """How to start the bin of the npm package ``spec`` with ``args``."""
    match = _EXACT.match(spec)
    node = shutil.which("node")
    if match is None or node is None:
        return npx_command(spec, args)
    name, version = match["name"], match["version"]
    root = get_app_dir() / "node" / f"{name.replace('/', '+')}@{version}"
    entry = _entry_point(root, name) or (_install(spec, root) and _entry_point(root, name))
    return [node, str(entry), *args] if entry else npx_command(spec, args)


def _entry_point(root: Path, name: str) -> Path | None:
    """The package's bin script; with several, the one named like the package."""
    package_dir = root / "node_modules" / name
    try:
        bins = json.loads((package_dir / "package.json").read_text(encoding="utf-8")).get("bin")
    except (OSError, ValueError):
        return None
    if isinstance(bins, dict):
        bins = bins.get(name.rsplit("/", 1)[-1]) or next(iter(bins.values()), None)
    if not isinstance(bins, str):
        return None
    entry = (package_dir / bins).resolve()
    return entry if entry.is_file() and entry.is_relative_to(package_dir.resolve()) else None


def _install(spec: str, root: Path) -> bool:
    """Installs ``spec`` beside ``root`` and moves it there whole, so a copy is never half installed."""
    npm = shutil.which("npm")
    if npm is None:
        return False
    root.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{root.name}-", dir=root.parent))
    try:
        options = ["--no-save", "--no-audit", "--no-fund", "--loglevel=error"]
        command = resolve_windows_command([npm, "install", "--prefix", str(staging), *options, spec])
        done = subprocess.run(command, capture_output=True, timeout=INSTALL_TIMEOUT, check=False)
        if done.returncode != 0:
            return False
        try:
            os.replace(staging, root)
        except OSError:
            return root.is_dir()  # another rae process installed it first
        return True
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    finally:
        shutil.rmtree(staging, ignore_errors=True)
