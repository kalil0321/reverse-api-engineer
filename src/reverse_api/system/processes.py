"""Child processes across platforms: stop them, decode their output, resolve Windows launchers."""

from __future__ import annotations

import asyncio
import contextlib
import locale
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any


async def stop_process(proc: asyncio.subprocess.Process) -> None:
    """Stop a child for good: ask, wait, then force, so a stopped run leaves no process behind."""
    if proc.returncode is not None:
        return
    try:
        proc.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=15.0)
        return
    except TimeoutError:
        pass
    try:
        proc.kill()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=15.0)
    except TimeoutError:
        return


# Spawn options that put a child and everything it starts in a group of their own, for stop_process_tree.
NEW_PROCESS_GROUP: dict[str, object] = (
    {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)} if sys.platform == "win32" else {"start_new_session": True}
)


async def stop_process_tree(proc: asyncio.subprocess.Process) -> None:
    """Stop a child started with NEW_PROCESS_GROUP and the processes it started, such as a tool it runs. On POSIX
    the group goes even when the child has exited, since what it started may still run in it."""
    if sys.platform == "win32":
        if proc.returncode is None:  # taskkill finds the tree through the child, so only while it runs
            taskkill = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
            try:
                killer = await asyncio.create_subprocess_exec(
                    taskkill, "/PID", str(proc.pid), "/T", "/F", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
                await asyncio.wait_for(killer.wait(), timeout=10.0)
            except (OSError, TimeoutError):
                pass  # stop_process below still stops the child itself
    elif isinstance(proc.pid, int) and proc.pid > 1:
        try:
            os.killpg(proc.pid, signal.SIGTERM)  # the group the child leads: it and its descendants
        except OSError:
            pass  # the group is gone already
        else:
            for _ in range(60):  # three seconds to stop, then SIGKILL
                try:
                    os.killpg(proc.pid, 0)
                except OSError:
                    break
                await asyncio.sleep(0.05)
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
    await stop_process(proc)


def running() -> dict[int, tuple[int, str]]:
    """Each process with its parent and its start time, which tells it from a later one given the same id. Empty without ``ps``."""
    try:
        listed = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,stat=,lstart="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    rows = [line.split(None, 3) for line in listed.splitlines()]
    return {int(row[0]): (int(row[1]), row[3].strip()) for row in rows if len(row) == 4 and not row[2].startswith("Z")}


def descendants(pid: int) -> dict[int, str]:
    """The processes started by ``pid``, and by those, with their start times: some are in groups of their own."""
    processes = running()
    found: dict[int, str] = {}
    todo = [pid]
    while todo:
        parent = todo.pop()
        started = {child: start for child, (above, start) in processes.items() if above == parent and child not in found}
        found |= started
        todo.extend(started)
    return found


def still_running(processes: dict[int, str]) -> dict[int, str]:
    """Those of ``processes`` that did not end, one that only took the id of another left out."""
    alive = running() if processes else {}
    return {pid: start for pid, start in processes.items() if alive.get(pid, (0, ""))[1] == start}


def _kill_tree(process: subprocess.Popen[bytes]) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True)
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
    process.kill()


def run_within(cmd: list[str], seconds: float, *, cwd: str, env: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
    """Runs a command and keeps what it prints. When its time is over it is stopped with all it started, such as a browser, and
    ``TimeoutExpired`` holds what it had printed."""
    process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd, env=env, start_new_session=sys.platform != "win32")
    with process:
        try:
            out, err = process.communicate(timeout=seconds)
        except subprocess.TimeoutExpired as expired:
            _kill_tree(process)
            try:
                out, err = process.communicate(timeout=5)
            except subprocess.TimeoutExpired:  # a process that left the group still holds the pipes
                out, err = expired.output or b"", expired.stderr or b""
                for pipe in (process.stdout, process.stderr):
                    if pipe:
                        pipe.close()
            raise subprocess.TimeoutExpired(cmd, seconds, out, err) from None
        except BaseException:
            _kill_tree(process)
            raise
    return subprocess.CompletedProcess(cmd, process.returncode, out, err)


def try_lock(handle: IO[Any]) -> bool:
    """An exclusive lock on the open file, without waiting; the OS releases it when its process ends."""
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


@contextmanager
def held_lock(path: Path, wait: float = 10.0) -> Iterator[bool]:
    """Holds an exclusive lock on ``path`` meanwhile; yields False when it could not be had within ``wait`` seconds."""
    try:
        handle = open(path, "a+b")
    except OSError:
        yield False
        return
    with handle:
        deadline = time.monotonic() + wait
        while not (held := try_lock(handle)) and time.monotonic() < deadline:
            time.sleep(0.02)
        yield held


def decode_process_output(output: bytes | str | None, *, utf8_stream: bool = False) -> str:
    """Decode UTF-8 or legacy output using the caller's stream contract.

    Native tools fall back as a whole to the system encoding. For Python
    clients configured with PYTHONIOENCODING=utf-8, retain valid UTF-8 spans
    around stray legacy bytes. Ambiguous byte sequences cannot identify
    an arbitrary mixed encoding reliably without this caller context.
    """
    if output is None:
        return ""
    if isinstance(output, bytes):
        try:
            text = output.decode("utf-8")
        except UnicodeDecodeError:
            # Retain valid UTF-8 characters even when a native child writes
            # legacy bytes into the same pipe. Keep ASCII with undecodable
            # bytes: it can be the trailing byte of a legacy multibyte glyph.
            encoding = locale.getencoding()
            if not utf8_stream:
                text = output.decode(encoding, errors="replace")
            else:
                escaped = output.decode("utf-8", errors="surrogateescape")
                text = re.sub(
                    r"[\x00-\x7f\udc80-\udcff]+",
                    lambda match: match.group().encode("utf-8", errors="surrogateescape").decode(encoding, errors="replace"),
                    escaped,
                )
    else:
        text = output
    return text.replace("\r\n", "\n").replace("\r", "\n")


def resolve_windows_command(argv: list[str]) -> list[str]:
    """Prefer native npm/npx entrypoints, and reject unsafe batch fallbacks.

    CreateProcess does not search PATHEXT, while .cmd files can invoke cmd.exe
    even with shell=False. list2cmdline does not escape batch metacharacters.
    """
    if sys.platform == "win32":
        return _resolve_batch_command(argv)
    return argv


def _resolve_batch_command(argv: list[str]) -> list[str]:
    executable = shutil.which(argv[0]) or argv[0]
    if Path(executable).suffix.lower() not in {".cmd", ".bat"}:
        return [executable, *argv[1:]]

    name = Path(executable).stem.lower()
    node = shutil.which("node")
    if name in {"npm", "npx"} and node and Path(node).suffix.lower() == ".exe":
        # Standard Node installs and npm's global Windows shims place npm here.
        for root in (Path(executable).parent, Path(node).parent):
            entrypoint = root / "node_modules" / "npm" / "bin" / f"{name}-cli.js"
            if entrypoint.is_file():
                return [node, str(entrypoint), *argv[1:]]

    # Maven and nonstandard shims have no universal native entrypoint. Never
    # silently interpret their paths/arguments as commands or variable expansion.
    if any(re.search(r'[&|<>^()%!"\r\n]', arg) for arg in [executable, *argv[1:]]):
        raise ValueError(
            "Cannot safely pass shell metacharacters to a Windows batch launcher. "
            "For npm/npx, use a Node.js installation with its native npm entrypoints; "
            "otherwise use a native executable or paths/arguments without batch metacharacters."
        )
    return [executable, *argv[1:]]


# The SDK default (1 MB) aborts a run when a tool returns a large screenshot.
SDK_MAX_BUFFER_SIZE = 32 * 1024 * 1024
