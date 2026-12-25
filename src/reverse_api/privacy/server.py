"""The process of a browser's MCP server: its messages pass through rae, and it ends when either side goes away."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..system.processes import descendants, resolve_windows_command, still_running

PATIENCE = 10.0
"""Seconds the server has to end by itself: it saves its recording then."""


class Server:
    def __init__(
        self,
        command: list[str],
        asked: Callable[[Any], None],
        answered: Callable[[bytes], bytes | None],
        patience: float = PATIENCE,
        temporary: Path | None = None,
    ) -> None:
        """``asked`` hears each message of the agent; ``answered`` gives the line the agent gets for one of the server.
        ``temporary`` is the server's own temporary folder, instead of the system's."""
        self._asked, self._answered, self._patience = asked, answered, patience
        self._over, self._heard, self._told_to_stop = threading.Event(), threading.Event(), False
        self._family: dict[int, str] = {}
        env = {**os.environ, **dict.fromkeys(("TMPDIR", "TMP", "TEMP"), str(temporary))} if temporary else None
        self._process = subprocess.Popen(resolve_windows_command(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)

    def serve(self) -> int:
        for name in ("SIGTERM", "SIGINT", "SIGHUP"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), self._stop)
        reader = threading.Thread(target=self._read, daemon=True)
        reader.start()
        for work in (self._forward, self._watch, self._know_family):
            threading.Thread(target=work, daemon=True).start()
        while not self._over.wait(0.5) and not self._told_to_stop:
            pass
        self._leave()
        reader.join(timeout=self._patience)
        return self._process.returncode or 0

    def _stop(self, *_: Any) -> None:
        self._told_to_stop = True  # an Event set from a signal can wait for itself

    def _watch(self) -> None:
        self._process.wait()
        self._over.set()

    def _forward(self) -> None:
        """The agent's messages, as they are: a stand-in in one reaches the site as a stand-in."""
        target = self._process.stdin
        assert target
        try:
            for line in sys.stdin.buffer:
                with contextlib.suppress(ValueError, RecursionError):
                    self._asked(json.loads(line))
                target.write(line)
                target.flush()
        except (OSError, ValueError):
            pass
        finally:
            self._over.set()

    def _read(self) -> None:
        assert self._process.stdout
        try:
            for line in self._process.stdout:
                if (answer := self._answered(line)) is not None:
                    sys.stdout.buffer.write(answer + b"\n")
                    sys.stdout.buffer.flush()
                self._heard.set()
        except (OSError, ValueError):
            pass
        finally:
            self._over.set()

    def _know_family(self) -> None:
        """Who the server started, asked after its answers: once it is dead, nothing tells which browser was its own."""
        while sys.platform != "win32":
            self._heard.wait()
            self._heard.clear()
            self._family = {**still_running(self._family), **descendants(self._process.pid)}
            time.sleep(2)

    def _close_input(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            if self._process.stdin:
                self._process.stdin.close()

    def _leave(self) -> None:
        """Lets the server end by itself, then ends it, and what is left of what it started."""
        if sys.platform != "win32":
            self._family = {**self._family, **descendants(self._process.pid)}
        threading.Thread(target=self._close_input, daemon=True).start()  # a server that reads nothing holds it up
        if not self._ends_within(self._patience):
            if sys.platform == "win32":
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(self._process.pid)], capture_output=True, timeout=10)
            self._process.terminate()
            if not self._ends_within(self._patience / 2):
                self._process.kill()
                self._ends_within(self._patience / 2)
        if sys.platform != "win32":
            end = time.monotonic() + self._patience / 2
            while (left := still_running(self._family)) and time.monotonic() < end:
                time.sleep(0.2)
            for pid in left:
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)

    def _ends_within(self, seconds: float) -> bool:
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._process.wait(timeout=seconds)
            return True
        return False
