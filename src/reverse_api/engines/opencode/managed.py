"""The OpenCode server rae starts itself: one for the process, stopped when rae exits, and its password."""

from __future__ import annotations

import atexit
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from urllib.parse import urlparse

from ...system.processes import NEW_PROCESS_GROUP, resolve_windows_command
from .settings import OpenCodeSetupError, opencode_npx_package
from .urls import LOOPBACK_HOSTS, display_url

_PASSWORD_ENV = ("OPENCODE_PASSWORD", "OPENCODE_SERVER_PASSWORD")  # OpenCode 2 reads both, the first one first

_PROCESS: subprocess.Popen[bytes] | None = None
_PROCESS_URL: str | None = None
_PROCESS_ENV_OVERRIDES: dict[str, str] = {}
_PROCESS_LOCK = threading.Lock()
_ATEXIT_REGISTERED = False
_MANAGED_PASSWORD: str | None = None  # printed by the server rae started; never put in its environment
_PASSWORD_LINE = re.compile(r"server password (\S+)")


def opencode_password(base_url: str | None = None) -> str:
    """The password rae sends: the one the server rae started printed, else the user's."""
    process = _PROCESS
    if base_url is not None and _MANAGED_PASSWORD is not None and base_url == _PROCESS_URL and process and process.poll() is None:
        return _MANAGED_PASSWORD
    for name in _PASSWORD_ENV:
        value = os.environ.get(name, "")
        if value:
            return value
    return ""


def manages(base_url: str) -> bool:
    """Whether the server at this address is the one rae started, still running."""
    return _PROCESS is not None and _PROCESS_URL == base_url and _PROCESS.poll() is None


def _server_address(base_url: str) -> tuple[str, int]:
    parsed = urlparse(base_url)
    host = parsed.hostname
    if parsed.scheme != "http" or not host or parsed.path not in {"", "/"}:
        raise OpenCodeSetupError(
            f"Cannot auto-start OpenCode for {display_url(base_url)!r}. Use a plain local http URL or start the custom server yourself."
        )
    if host not in LOOPBACK_HOSTS:
        raise OpenCodeSetupError(f"Refusing to auto-start OpenCode on non-loopback host {host!r}. Start that server yourself or disable auto-start.")
    try:
        port = parsed.port or 80
    except ValueError as e:
        raise OpenCodeSetupError(f"Invalid OpenCode server URL {base_url!r}: {e}") from e
    return host, port


def _start_managed_server(
    base_url: str,
    env_overrides: Mapping[str, str] | None = None,
) -> tuple[subprocess.Popen[bytes], str, bool]:
    """Start the configured OpenCode npm package once for this process. ``env_overrides`` None takes the one running."""

    global _ATEXIT_REGISTERED, _MANAGED_PASSWORD, _PROCESS, _PROCESS_ENV_OVERRIDES, _PROCESS_URL

    desired_env = dict(env_overrides or {})

    with _PROCESS_LOCK:
        if _PROCESS is not None and _PROCESS.poll() is None:
            if _PROCESS_URL != base_url:
                raise OpenCodeSetupError(
                    f"RAE already manages OpenCode at {display_url(_PROCESS_URL or '')}; "
                    f"it cannot also start {display_url(base_url)} in the same process."
                )
            if env_overrides is not None and _PROCESS_ENV_OVERRIDES != desired_env:
                raise OpenCodeSetupError("The managed OpenCode server needs different provider configuration; restart it and retry.")
            return _PROCESS, opencode_npx_package(), False

        host, port = _server_address(base_url)
        npx = shutil.which("npx")
        if npx is None or shutil.which("node") is None:
            raise OpenCodeSetupError(
                "OpenCode is not running and Node.js/npx is unavailable. Install Node.js 20+ or start `opencode serve` manually."
            )

        package = opencode_npx_package()
        try:
            argv = resolve_windows_command([npx, "-y", package, "serve", "--hostname", host, "--port", str(port)])
        except ValueError as e:
            raise OpenCodeSetupError(str(e)) from e
        child_env = os.environ.copy()
        child_env.update(desired_env)
        # Without one, the server makes its own password and prints it. One given through the environment would
        # reach every tool the agent runs.
        for name in _PASSWORD_ENV:
            child_env.pop(name, None)
        try:
            process = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=child_env,
                **NEW_PROCESS_GROUP,
            )
        except OSError as e:
            raise OpenCodeSetupError(f"Could not start `{package}` through npx: {e}") from e

        _MANAGED_PASSWORD = None
        _PROCESS = process
        _PROCESS_URL = base_url
        threading.Thread(target=_read_server_output, args=(process,), name="rae-opencode-output", daemon=True).start()
        _PROCESS_ENV_OVERRIDES = desired_env
        if not _ATEXIT_REGISTERED:
            atexit.register(stop_managed_opencode_server)
            _ATEXIT_REGISTERED = True
        return process, package, True


def _read_server_output(process: subprocess.Popen[bytes]) -> None:
    """Takes the password the server prints, then drains its output so that it never blocks on a full pipe."""
    global _MANAGED_PASSWORD
    if process.stdout is None:
        return
    for raw in process.stdout:
        match = _PASSWORD_LINE.search(raw.decode("utf-8", "replace"))
        if match and _MANAGED_PASSWORD is None and _PROCESS is process:
            _MANAGED_PASSWORD = match[1]


def stop_managed_opencode_server() -> None:
    """Stop the OpenCode child process started by RAE, if any."""

    global _MANAGED_PASSWORD, _PROCESS, _PROCESS_ENV_OVERRIDES, _PROCESS_URL

    with _PROCESS_LOCK:
        process = _PROCESS
        _PROCESS = None
        _PROCESS_URL = None
        _PROCESS_ENV_OVERRIDES = {}
        _MANAGED_PASSWORD = None

    if process is None:
        return
    if sys.platform == "win32":
        _stop_windows_tree(process)
        return
    # npx -> node -> opencode: the launcher can exit and leave the server listening. It was started in a session of
    # its own, so its process group holds the whole tree, whether the launcher is still there or not.
    if process.poll() is None:
        try:
            process.terminate()
        except OSError:
            pass
    _stop_group(process.pid)
    if process.poll() is None:
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


def _stop_windows_tree(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    # npx.cmd -> node -> opencode: terminating only the launcher leaves
    # the server listening. Kill its tree while the parent PID still exists.
    taskkill = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
    try:
        result = subprocess.run(
            [taskkill, "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5, check=False,
        )
        if result.returncode == 0:
            process.wait(timeout=3)
            return
    except (OSError, subprocess.TimeoutExpired):
        pass  # Best-effort parent cleanup if taskkill is unavailable.
    try:
        process.terminate()
    except OSError:
        return
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=3)


def _stop_group(pid: object, grace: float = 3.0) -> None:
    """SIGTERM to a process group, then SIGKILL once the grace period ends with any of its members left."""
    # Only a real child's id: process group 1 is everything the init process leads.
    if not isinstance(pid, int) or pid <= 1 or not hasattr(os, "killpg"):
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        return  # no such group: everything in it already exited
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        try:
            os.killpg(pid, 0)
        except OSError:
            return
        time.sleep(0.05)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass
