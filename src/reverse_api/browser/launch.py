"""Starts a Chrome of rae's own: the installed one, as a person would open it, on a profile kept between captures."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import IO, Any

from ..paths import get_app_dir
from ..system.processes import try_lock
from .chrome import socket_at

_STARTS_WITHIN = 30.0


def chrome_program() -> str | None:
    """The Chrome installed on this machine."""
    places: list[Path] = []
    if sys.platform == "darwin":
        places = [root / "Google Chrome.app/Contents/MacOS/Google Chrome" for root in (Path("/Applications"), Path.home() / "Applications")]
    elif sys.platform == "win32":
        roots = [os.environ.get(name) for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        places = [Path(root) / "Google/Chrome/Application/chrome.exe" for root in roots if root]
    else:
        names = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")
        places = [Path(found) for name in names if (found := shutil.which(name))]
    return next((str(place) for place in places if place.is_file()), None)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class OwnChrome:
    """``with OwnChrome(program) as address``: the DevTools address of a Chrome that ends with the block; none when
    ``stop`` was set before it answered."""

    def __init__(self, program: str, *extra: str, stop: threading.Event | None = None) -> None:
        self.program, self.extra, self.stop = program, extra, stop or threading.Event()
        self._lock: IO[Any] | None = None
        self._spare: str | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._answered = False

    def _profile(self) -> Path:
        """rae's kept profile, or an empty one while another capture has it."""
        kept = get_app_dir() / "chrome"
        kept.mkdir(parents=True, exist_ok=True, mode=0o700)
        handle = open(kept / "rae.lock", "a+b")
        if try_lock(handle):
            self._lock = handle
            return kept
        handle.close()
        self._spare = tempfile.mkdtemp(prefix="rae-chrome-")
        return Path(self._spare)

    def __enter__(self) -> str:
        try:
            return self._start()
        except BaseException:
            self.__exit__()
            raise

    def _start(self) -> str:
        # A port picked here: with port 0 Chrome tells sites that it is automated.
        port, profile = _free_port(), self._profile()
        arguments = [
            f"--user-data-dir={profile}", f"--remote-debugging-port={port}", "--no-first-run", "--no-default-browser-check",
            "--hide-crash-restore-bubble", "--disable-search-engine-choice-screen", *self.extra, "about:blank",
        ]  # fmt: skip
        # A session of its own: ctrl+c ends the capture, which then closes Chrome.
        self._process = subprocess.Popen(
            [self.program, *arguments], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
        )
        until = time.monotonic() + _STARTS_WITHIN
        while time.monotonic() < until and self._process.poll() is None:
            try:
                address = socket_at(f"http://127.0.0.1:{port}")
            except (OSError, ValueError):
                time.sleep(0.1)
                if self.stop.is_set():
                    return ""
                continue
            self._answered = True
            return address
        raise RuntimeError("Chrome did not start")

    def __exit__(self, *_: object) -> None:
        try:
            if self._process:
                self._end(self._process)
        finally:
            if self._lock:
                self._lock.close()
            if self._spare:
                shutil.rmtree(self._spare, ignore_errors=True)

    def _end(self, process: subprocess.Popen[bytes]) -> None:
        """Chrome's own processes end with this one, the first."""
        for ask, wait in ((lambda: None, 5 if self._answered else 0), (process.terminate, 5), (process.kill, 5)):
            ask()  # first nothing: told to close, it saves its profile before it ends
            try:
                process.wait(timeout=wait)
                return
            except subprocess.TimeoutExpired:
                continue
