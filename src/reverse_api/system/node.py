"""The npm packages rae starts, such as the browser MCP servers: from a copy of their own, without npx.

npx spends most of a second resolving a package before it starts it, on every run. For an exact version, rae keeps
a copy under its data directory and starts it with node. Without one, the run goes through npx as before, and a
process of its own installs the copy for the next runs, so no run waits for an install.

These packages need no install scripts, so none runs, through npx or rae's own install.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..paths import get_app_dir

_EXACT = re.compile(r"^(?P<name>(?:@[a-z0-9][\w.-]*/)?[a-z0-9][\w.-]*)@(?P<version>\d+\.\d+\.\d+(?:[-+][\w.-]+)?)$")
INSTALL_TIMEOUT = 300.0


def npx_command(spec: str, args: list[str]) -> list[str]:
    return ["npx", "-y", "--ignore-scripts", spec, *args]


def node_command(spec: str, args: list[str]) -> list[str]:
    """How to start the bin of the npm package ``spec`` with ``args``."""
    match = _EXACT.match(spec)
    node = trusted_which("node")
    if match is None or node is None:
        return npx_command(spec, args)
    try:
        root = _copy_root(match["name"], match["version"])
    except OSError:
        return npx_command(spec, args)  # no data directory rae can use
    entry = _entry_point(root, match["name"], match["version"])
    if entry is None:
        _install_later(spec, root)
        return npx_command(spec, args)
    return [node, str(entry), *args]


def _trusted_dirs() -> list[str]:
    """PATH's absolute directories other than the working directory, which Windows would search first."""
    here = os.path.realpath(os.getcwd())
    return [d for d in os.environ.get("PATH", "").split(os.pathsep) if d and os.path.isabs(d) and os.path.realpath(d) != here]


def trusted_which(name: str) -> str | None:
    """``name`` in the trusted directories of PATH."""
    extensions = [""] if os.name != "nt" else [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep) if e]
    for directory in _trusted_dirs():
        for extension in extensions:
            candidate = os.path.join(directory, name + extension)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


def _copy_root(name: str, version: str) -> Path:
    return get_app_dir() / "node" / f"{name.replace('/', '+')}@{version}"


def _entry_point(root: Path, name: str, version: str) -> Path | None:
    """The bin script of a whole copy of ``name`` at ``version``; with several bins, the one named like the package.

    Anything else, damaged or not what it says, is no copy at all.
    """
    try:
        package_dir = root / "node_modules" / name
        manifest_path = package_dir / "package.json"
        if package_dir.is_symlink() or not package_dir.resolve().is_relative_to(root.resolve()) or not manifest_path.is_file():
            return None
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or manifest.get("name") != name or manifest.get("version") != version:
            return None
        bins = manifest.get("bin")
        if isinstance(bins, dict):
            bins = bins.get(name.rsplit("/", 1)[-1]) or next(iter(bins.values()), None)
        if not isinstance(bins, str):
            return None
        entry = (package_dir / bins).resolve()
        return entry if entry.is_file() and entry.is_relative_to(package_dir.resolve()) else None
    except (OSError, ValueError, RuntimeError):
        return None


def _install_later(spec: str, root: Path) -> None:
    """Starts ``install`` in a process of its own, which outlives this run and never delays it."""
    detach: dict[str, Any]
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW  # DETACHED_PROCESS would open a window for npm
        detach = {"creationflags": flags}
    else:
        detach = {"start_new_session": True}
    try:
        root.parent.mkdir(parents=True, exist_ok=True)
        # -P and a working directory of rae's own: the working directory can never stand in for rae's code.
        process = subprocess.Popen(
            [sys.executable, "-P", "-m", "reverse_api.system.node", spec, str(root)],
            cwd=root.parent,
            # The PATH trusted here: in the installer's own folder the working directory would pass again.
            env={**os.environ, "PATH": os.pathsep.join(_trusted_dirs())},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            **detach,
        )
    except OSError:
        return
    threading.Thread(target=process.wait, daemon=True).start()  # reaped as soon as it ends


def _npm_command(node: str, npm: str) -> list[str]:
    """npm run by the trusted node, so nothing it starts looks node up elsewhere."""
    script = Path(os.path.realpath(npm))
    if script.suffix == ".js":
        return [node, str(script)]
    if script.suffix.lower() == ".cmd":
        for folder in (script.parent, Path(node).parent):
            entry = folder / "node_modules" / "npm" / "bin" / "npm-cli.js"
            if entry.is_file():
                return [node, str(entry)]
        raise ValueError("npm has no npm-cli.js beside it")
    return [npm]


def installed_entry(spec: str) -> Path | None:
    """The bin script of rae's copy of ``spec``, when it has one."""
    match = _EXACT.match(spec)
    return _entry_point(_copy_root(match["name"], match["version"]), match["name"], match["version"]) if match else None


def install(spec: str, root: Path | None = None, *, wait: bool = False) -> bool:
    """Installs ``spec`` as rae's copy at ``root``: one process at a time, published whole, a damaged copy replaced.
    ``wait`` lets another process that installs it finish first."""
    match = _EXACT.match(spec)
    if match and root is None:
        root = _copy_root(match["name"], match["version"])
    node, npm = trusted_which("node"), trusted_which("npm")
    if match is None or root is None or node is None or npm is None:
        return False
    name, version = match["name"], match["version"]
    try:
        root.parent.mkdir(parents=True, exist_ok=True)
        with _exclusive(root.with_name(f"{root.name}.lock"), wait=wait) as mine:
            if not mine:
                return False  # another process is installing it
            if _entry_point(root, name, version):
                return True
            staging = Path(tempfile.mkdtemp(prefix=f".{root.name}-", dir=root.parent))
            try:
                options = ["--ignore-scripts", "--no-save", "--no-audit", "--no-fund", "--loglevel=error"]
                done = subprocess.run(
                    [*_npm_command(node, npm), "install", "--prefix", str(staging), *options, spec],
                    cwd=root.parent,
                    env={**os.environ, "PATH": os.pathsep.join(_trusted_dirs())},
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


@contextmanager
def _exclusive(lock: Path, *, wait: bool = False) -> Iterator[bool]:
    """Holds ``lock`` for the install, or yields False when another process does and it is not to ``wait``. The system releases it when the
    holder ends, even by a crash, so no stale lock is ever left to clear."""
    with open(lock, "a+b") as handle:
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


if __name__ == "__main__":
    sys.exit(0 if len(sys.argv) == 3 and install(sys.argv[1], Path(sys.argv[2])) else 1)
