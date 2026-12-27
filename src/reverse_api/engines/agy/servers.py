"""rae's browser server in agy's own configuration, added for a run and removed after it."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from ...paths import get_app_dir
from ...system.processes import decode_process_output, resolve_windows_command, try_lock
from . import program

# The browser MCP server of an agent run, in agy's configuration as rae-browser-<run id>-<token>. rae removes only the
# servers it recorded in its own data folder, once the run that holds their lock file is gone.
MCP_PREFIX = "rae-browser-"


def agy_mcp(*args: str) -> subprocess.CompletedProcess[str] | None:
    """Run `agy mcp ...`; None when agy is missing or does not answer."""
    binary = program.agy_binary()
    if binary is None:
        return None
    try:
        # Its own group: a Ctrl-C meant for rae must not cut agy off halfway through changing its configuration.
        windows = sys.platform == "win32"
        done = subprocess.run(
            resolve_windows_command([binary, "mcp", *args]),
            capture_output=True,
            timeout=60,
            start_new_session=not windows,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if windows else 0,
        )
        return subprocess.CompletedProcess(done.args, done.returncode, decode_process_output(done.stdout), decode_process_output(done.stderr))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _servers_dir() -> Path:
    return get_app_dir() / "agy-browser-servers"


def _tool_cache() -> Path:
    """Where agy keeps a copy of each MCP server's tool definitions; it stays after the server is removed."""
    return Path.home() / ".gemini" / "antigravity-cli" / "mcp"


def _listed() -> dict[str, str] | None:
    """agy's MCP servers by name, with their command line; None when agy does not list them."""
    out = agy_mcp("list")
    if out is None or out.returncode != 0 or "\ufffd" in out.stdout:
        return None
    servers = {}
    for line in out.stdout.splitlines():
        parts = line.split(maxsplit=3)  # NAME TYPE STATUS COMMAND/URL
        if len(parts) == 4 and parts[0] != "NAME":
            servers[parts[0]] = parts[3].strip()
    return servers


def _unregister(name: str, command: list[str]) -> bool:
    """Remove a server rae added, and the tool copy agy keeps for it. True once agy no longer has it as rae added it."""
    listed = _listed()
    if listed is None:
        return False  # agy cannot say: the record stays for the next run
    if name in listed and listed[name] != " ".join(command):
        return True  # a server of that name with another command is not the one rae added: it and its files stay
    if name in listed:
        removed = agy_mcp("remove", name)
        if removed is None or removed.returncode != 0:
            return False
    cache = _tool_cache() / name
    if cache.is_dir() and not cache.is_symlink():
        shutil.rmtree(cache, ignore_errors=True)
    return True


class BrowserServerEntry:
    """One agent run's browser server in agy's configuration, recorded and locked under rae's data folder.

    register and unregister run in threads and take one lock, so neither interleaves with the other. Once unregister
    ran, register adds nothing: an add an interrupt left for later cannot leave a server no one removes.
    """

    def __init__(self, run_id: str, command: list[str]) -> None:
        self.name = f"{MCP_PREFIX}{run_id}-{secrets.token_hex(3)}"
        self.command = command
        self._record = _servers_dir() / f"{self.name}.json"
        self._lock: Any = None
        self._mutex = threading.Lock()
        self._recorded = False  # whether agy may have the server: from the record's write until its removal
        self._closed = False

    def register(self) -> str | None:
        """Record, lock, then add the server. The error when agy refused it; what agy saved anyway is removed."""
        with self._mutex:
            if self._closed:
                return "the run stopped before its browser server was added"
            self._record.parent.mkdir(parents=True, exist_ok=True)
            lock = open(self._record.with_suffix(".lock"), "a+")  # noqa: SIM115  # held for the run
            if not try_lock(lock):
                lock.close()
                return f"could not lock {self._record.with_suffix('.lock')}"
            self._lock = lock
            self._record.write_text(json.dumps({"name": self.name, "command": self.command}), encoding="utf-8")
            self._recorded = True
            added = agy_mcp("add", self.name, "--", *self.command)
            if added is not None and added.returncode == 0:
                return None
            said = (added.stderr or added.stdout).strip() if added is not None else "agy did not answer"
            if not self._remove():
                said += "; its entry stays for the next agent run to remove"
            return said

    def unregister(self) -> bool:
        """Remove the server, once any add in progress has finished; False leaves the record for the next agent run."""
        with self._mutex:
            self._closed = True
            return self._remove()

    def _remove(self) -> bool:
        # Called with the mutex held.
        done = not self._recorded or _unregister(self.name, self.command)
        if done:
            self._recorded = False
            _unlink(self._record)
        if self._lock is not None:
            self._lock.close()
            self._lock = None
            if done:
                _unlink(self._record.with_suffix(".lock"))
        return done


def _unlink(path: Path) -> None:
    """Delete a file another process may hold open: on Windows that fails, and the next run tries again."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def reclaim_left_servers() -> None:
    """Remove the browser servers of agent runs that ended without removing theirs, such as a run that crashed."""
    try:
        records = sorted(_servers_dir().glob(f"{MCP_PREFIX}*.json"))
    except OSError:
        return
    for record in records:
        lock_path = record.with_suffix(".lock")
        try:
            # Never created here: a lock its run already deleted would otherwise stay forever.
            handle = os.fdopen(os.open(lock_path, os.O_RDWR), "r+")
        except OSError:
            continue
        done = False
        try:
            if not try_lock(handle):
                continue  # its run is still going
            data = json.loads(record.read_text(encoding="utf-8"))
            name, command = data["name"], data["command"]
            if isinstance(name, str) and name.startswith(MCP_PREFIX) and isinstance(command, list) and all(isinstance(c, str) for c in command):
                done = _unregister(name, command)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        finally:
            handle.close()
        if done:
            _unlink(record)
            _unlink(lock_path)
