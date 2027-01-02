"""Child processes across platforms: stop them, decode their output, resolve Windows launchers."""

from __future__ import annotations

import asyncio
import locale
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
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
NEW_PROCESS_GROUP: dict[str, Any] = (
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


def running() -> dict[int, tuple[int, str]] | None:
    """Each process with its parent and start time, or None when ps cannot even see this process."""
    try:
        listed = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,stat=,lstart="], capture_output=True, text=True, timeout=10)
        if listed.returncode:
            return None
        rows = (line.split(None, 3) for line in listed.stdout.splitlines())
        live = {int(row[0]): (int(row[1]), row[3].strip()) for row in rows if len(row) == 4 and not row[2].startswith("Z")}
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return live if os.getpid() in live else None


def descendants(pid: int) -> dict[int, str]:
    """The processes started by ``pid``, and by those, with their start times: some are in groups of their own."""
    processes = running()
    if processes is None:
        return {}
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
    if not processes or (alive := running()) is None:
        return {}  # only send signals to workers whose start time we can verify
    return {pid: start for pid, start in processes.items() if alive.get(pid, (0, ""))[1] == start}


def _adopt(process: subprocess.Popen[bytes], job: int | None) -> None:
    """Put what a client started in its job: Python from the Microsoft Store runs outside the job it is started in."""
    if sys.platform == "win32" and job:
        import ctypes
        from ctypes import wintypes

        class Entry(ctypes.Structure):
            _fields_ = [
                ("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD), ("heap", ctypes.c_size_t),
                ("module", wintypes.DWORD), ("threads", wintypes.DWORD), ("parent", wintypes.DWORD),
                ("priority", ctypes.c_long), ("flags", wintypes.DWORD), ("name", wintypes.WCHAR * 260),
            ]

        handle_type, pointer = wintypes.HANDLE, ctypes.c_void_p
        kernel = ctypes.WinDLL("kernel32")  # an instance of its own, so these types change no other caller
        kernel.CreateToolhelp32Snapshot.restype = kernel.OpenProcess.restype = handle_type
        kernel.Process32FirstW.argtypes = kernel.Process32NextW.argtypes = [handle_type, pointer]
        kernel.GetProcessTimes.argtypes = [handle_type, pointer, pointer, pointer, pointer]
        kernel.IsProcessInJob.argtypes = [handle_type, handle_type, pointer]
        kernel.AssignProcessToJobObject.argtypes = [handle_type, handle_type]
        kernel.CloseHandle.argtypes = [handle_type]

        def started(handle: int) -> int:
            created, other = ctypes.c_uint64(), ctypes.c_uint64()
            known = kernel.GetProcessTimes(handle, ctypes.byref(created), *[ctypes.byref(other)] * 3)
            return created.value if known else 0

        children: dict[int, list[int]] = {}
        snapshot = kernel.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
        entry = Entry(size=ctypes.sizeof(Entry))
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            children.setdefault(entry.parent, []).append(entry.pid)
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
        kernel.CloseHandle(snapshot)

        todo = [(process.pid, started(int(getattr(process, "_handle", 0))))]
        while todo:
            parent, since = todo.pop()
            for pid in children.pop(parent, []):
                handle = kernel.OpenProcess(0x1101, False, pid)  # PROCESS_TERMINATE, SET_QUOTA, QUERY_LIMITED_INFORMATION
                if not handle:
                    continue
                # One older than its parent only names an id that was taken again.
                if since and (at := started(handle)) >= since:
                    inside = wintypes.BOOL()
                    if kernel.IsProcessInJob(handle, job, ctypes.byref(inside)) and not inside:
                        kernel.AssignProcessToJobObject(job, handle)
                    todo.append((pid, at))
                kernel.CloseHandle(handle)


def _kill_tree(process: subprocess.Popen[bytes], family: dict[int, str], job: int | None) -> None:
    if sys.platform == "win32":
        import ctypes

        kernel = ctypes.windll.kernel32
        handle = ctypes.c_void_p(job)
        _adopt(process, job)
        if not job or not kernel.TerminateJobObject(handle, 1):
            _stop_windows_tree(process)
            return

        class Accounting(ctypes.Structure):
            _fields_ = [
                ("times", ctypes.c_int64 * 4), ("faults", ctypes.c_ulong), ("total", ctypes.c_ulong),
                ("active", ctypes.c_ulong), ("terminated", ctypes.c_ulong),
            ]

        counts = Accounting()
        deadline = time.monotonic() + 3
        while kernel.QueryInformationJobObject(handle, 1, ctypes.byref(counts), ctypes.sizeof(counts), None):
            if not counts.active:
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        raise OSError("could not confirm that the client's processes stopped")
    else:
        if process.poll() is None:
            family.update(descendants(process.pid))
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        process.kill()
        deadline = time.monotonic() + 3
        while family := still_running(family):
            for pid in family:
                with suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, signal.SIGKILL)
            if time.monotonic() >= deadline:
                raise OSError("could not stop all the client's processes")
            time.sleep(0.05)


def run_within(cmd: list[str], seconds: float, *, cwd: str, env: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
    """Run a client until its deadline, keeping partial output on timeout."""
    deadline = time.monotonic() + seconds
    family: dict[int, str] = {}
    job = None
    with subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd, env=env, start_new_session=sys.platform != "win32"
    ) as process:
        if sys.platform == "win32":
            import ctypes

            kernel = ctypes.windll.kernel32
            kernel.CreateJobObjectW.restype = ctypes.c_void_p
            job = kernel.CreateJobObjectW(None, None)
            handle = ctypes.c_void_p(getattr(process, "_handle", 0))
            if job and not kernel.AssignProcessToJobObject(ctypes.c_void_p(job), handle):
                kernel.CloseHandle(ctypes.c_void_p(job))
                job = None
        try:
            while True:
                remaining = deadline - time.monotonic()
                try:
                    out, err = process.communicate(timeout=min(remaining, 0.5))
                    return subprocess.CompletedProcess(cmd, process.returncode, out, err)
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline:
                        raise
                    # A detached worker loses its parent id when the launcher exits.
                    if sys.platform == "win32":
                        _adopt(process, job)
                    elif process.poll() is None:
                        family.update(descendants(process.pid))
        except BaseException as error:
            _kill_tree(process, family, job)
            if not isinstance(error, subprocess.TimeoutExpired):
                raise
            try:
                out, err = process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                out, err = error.output or b"", error.stderr or b""
            raise subprocess.TimeoutExpired(cmd, seconds, out, err) from None
        finally:
            if sys.platform == "win32" and job:
                kernel.CloseHandle(ctypes.c_void_p(job))


def stop_started_tree(process: subprocess.Popen[Any]) -> None:
    """``stop_process_tree`` for a plain ``Popen``, started with NEW_PROCESS_GROUP too."""
    if sys.platform == "win32":
        _stop_windows_tree(process)
    else:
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


def _stop_windows_tree(process: subprocess.Popen[Any]) -> None:
    if process.poll() is not None:
        return
    # npx.cmd -> node -> tool: terminating only the launcher leaves the tool running. Kill its tree while the
    # parent PID still exists.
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
    if not isinstance(pid, int) or pid <= 1 or not hasattr(os, "killpg") or not hasattr(signal, "SIGKILL"):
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


def run_setup(
    argv: list[str], timeout: float, env: dict[str, str] | None = None, cwd: str | None = None
) -> subprocess.CompletedProcess[str]:
    """``subprocess.run`` for a command a run waits for before it starts. In the session, the command and what it
    started end with the run when it is stopped: the run's event loop, held up here, cannot. Outside it, the command
    stays in the terminal's own process group, where ctrl+c reaches it."""
    from ..repl.ledger import active

    session, pipe = active(), subprocess.PIPE
    options: dict[str, Any] = {"stdout": pipe, "stderr": pipe, "encoding": "utf-8", "errors": "replace", "env": env, "cwd": cwd}
    if session is None:
        return subprocess.run(argv, timeout=timeout, **options)
    options.update(NEW_PROCESS_GROUP)
    if session.stopping:
        raise asyncio.CancelledError
    deadline = time.monotonic() + timeout
    with subprocess.Popen(argv, **options) as process:
        try:
            while True:
                try:
                    out, err = process.communicate(timeout=0.2)
                    return subprocess.CompletedProcess(argv, process.returncode, out, err)
                except subprocess.TimeoutExpired:
                    if session.stopping:
                        raise asyncio.CancelledError from None
                    if time.monotonic() > deadline:
                        raise subprocess.TimeoutExpired(argv, timeout) from None
        except BaseException:
            with suppress(subprocess.TimeoutExpired):
                stop_started_tree(process)
            raise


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
    return _resolve_batch_command(argv) if sys.platform == "win32" else argv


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
