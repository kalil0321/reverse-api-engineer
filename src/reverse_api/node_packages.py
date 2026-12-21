"""The npm packages rae starts, such as the browser MCP servers: from a copy of their own, without npx.

npx spends most of a second resolving a package before it starts it, on every run. For an exact version, rae keeps
a copy under its data directory and starts it with node. Without one, the run goes through npx as before, and a
process of its own installs the copy for the next runs, so no run waits for an install.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .runtime_commands import resolve_windows_command
from .utils import get_app_dir

_EXACT = re.compile(r"^(?P<name>(?:@[a-z0-9][\w.-]*/)?[a-z0-9][\w.-]*)@(?P<version>\d+\.\d+\.\d+(?:[-+][\w.-]+)?)$")
INSTALL_TIMEOUT = 300.0
_LOCK_STALE = INSTALL_TIMEOUT + 60


def npx_command(spec: str, args: list[str]) -> list[str]:
    return ["npx", "-y", spec, *args]


def node_command(spec: str, args: list[str]) -> list[str]:
    """How to start the bin of the npm package ``spec`` with ``args``."""
    match = _EXACT.match(spec)
    node = trusted_which("node")
    if match is None or node is None:
        return npx_command(spec, args)
    try:
        root = _copy_root(match["name"], match["version"])
        entry = _entry_point(root, match["name"], match["version"])
        if entry is None:
            _install_later(spec, root)
    except OSError:
        entry = None
    return [node, str(entry), *args] if entry else npx_command(spec, args)


def trusted_which(name: str) -> str | None:
    """``name`` in the absolute directories of PATH, never in the working directory, which Windows searches first."""
    extensions = [""] if os.name != "nt" else [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep) if e]
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not directory or not os.path.isabs(directory):
            continue
        for extension in extensions:
            candidate = os.path.join(directory, name + extension)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


def _copy_root(name: str, version: str) -> Path:
    return get_app_dir() / "node" / f"{name.replace('/', '+')}@{version}"


def _lock_path(root: Path) -> Path:
    return root.with_name(f"{root.name}.lock")


def _entry_point(root: Path, name: str, version: str) -> Path | None:
    """The bin script of a whole copy of ``name`` at ``version``; with several bins, the one named like the package."""
    package_dir = root / "node_modules" / name
    try:
        if package_dir.is_symlink() or not package_dir.resolve().is_relative_to(root.resolve()):
            return None
        manifest = json.loads((package_dir / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(manifest, dict) or manifest.get("name") != name or manifest.get("version") != version:
        return None
    bins = manifest.get("bin")
    if isinstance(bins, dict):
        bins = bins.get(name.rsplit("/", 1)[-1]) or next(iter(bins.values()), None)
    if not isinstance(bins, str):
        return None
    entry = (package_dir / bins).resolve()
    return entry if entry.is_file() and entry.is_relative_to(package_dir.resolve()) else None


def _install_later(spec: str, root: Path) -> None:
    """Starts ``install`` in a process of its own, which outlives this run and never delays it."""
    if _locked(_lock_path(root)):
        return
    detach: dict[str, Any]
    if os.name == "nt":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        detach = {"creationflags": flags | getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    else:
        detach = {"start_new_session": True}
    try:
        subprocess.Popen(
            [sys.executable, "-m", "reverse_api.node_packages", spec, str(root)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            **detach,
        )
    except OSError:
        pass


def install(spec: str, root: Path) -> bool:
    """Installs ``spec`` as rae's copy at ``root``: one process at a time, published whole, a damaged copy replaced."""
    match = _EXACT.match(spec)
    if match is None:
        return False
    name, version = match["name"], match["version"]
    lock = _lock_path(root)
    try:
        root.parent.mkdir(parents=True, exist_ok=True)
        if not _acquire(lock):
            return False
    except OSError:
        return False
    try:
        if _entry_point(root, name, version):
            return True
        npm = trusted_which("npm")
        if npm is None:
            return False
        staging = Path(tempfile.mkdtemp(prefix=f".{root.name}-", dir=root.parent))
        try:
            # Without install scripts nothing of the package runs before it is checked; these servers need none.
            options = ["--ignore-scripts", "--no-save", "--no-audit", "--no-fund", "--loglevel=error"]
            command = resolve_windows_command([npm, "install", "--prefix", str(staging), *options, spec])
            done = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=INSTALL_TIMEOUT,
                check=False,
            )
            if done.returncode != 0 or _entry_point(staging, name, version) is None:
                return False
            if root.exists() or root.is_symlink():
                broken = root.with_name(f".{root.name}-broken-{os.getpid()}")
                os.replace(root, broken)
                if broken.is_dir() and not broken.is_symlink():
                    shutil.rmtree(broken, ignore_errors=True)
                else:
                    broken.unlink(missing_ok=True)
            os.replace(staging, root)
            return True
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    finally:
        lock.unlink(missing_ok=True)


def _acquire(lock: Path) -> bool:
    for _ in range(2):
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            return True
        except FileExistsError:
            if not _stale(lock):
                return False
            lock.unlink(missing_ok=True)
    return False


def _locked(lock: Path) -> bool:
    return lock.exists() and not _stale(lock)


def _stale(lock: Path) -> bool:
    try:
        return time.time() - lock.stat().st_mtime > _LOCK_STALE
    except OSError:
        return False


if __name__ == "__main__":
    sys.exit(0 if len(sys.argv) == 3 and install(sys.argv[1], Path(sys.argv[2])) else 1)
