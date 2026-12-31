"""Manual capture: the user browses, rae records the traffic."""

from __future__ import annotations

import asyncio
import contextlib
import json
import signal
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from types import FrameType
from urllib.parse import urlsplit

from rich.console import Console
from rich.markup import escape

from ..paths import get_har_dir
from ..runs.naming import get_timestamp
from .address import normalize_url
from .chrome import user_chrome_socket
from .devtools import DevToolsError
from .launch import OwnChrome, chrome_program
from .window import WindowRecording

console = Console()

ACCEPT_WITHIN = 90.0
"""Seconds the user has to click Allow, when their Chrome asks."""


class ManualBrowser:
    """``own_chrome`` records a new window of the user's Chrome; otherwise rae opens a Chrome of its own."""

    def __init__(self, run_id: str, prompt: str, output_dir: str | None = None, own_chrome: bool = False) -> None:
        self.run_id = run_id
        self.prompt = prompt
        self.own_chrome = own_chrome
        self.har_dir = get_har_dir(run_id, output_dir)
        self.har_path = self.har_dir / "recording.har"
        self.metadata_path = self.har_dir / "metadata.json"
        self._start_time: str | None = None
        # Set from another thread, the session's esc, or from a signal.
        self._stop = threading.Event()
        self._quits = False
        self._ended_by_stop = False

    def stop(self) -> None:
        """Ends the browsing, as closing the browser does; the capture so far is saved."""
        self._stop.set()

    @property
    def stopped(self) -> bool:
        """Whether the browsing ended by stop() rather than by closing the browser."""
        return self._ended_by_stop

    def _on_signal(self, signum: int, frame: FrameType | None) -> None:
        self._quits = True
        self._stop.set()

    @contextlib.contextmanager
    def _signals(self) -> Iterator[None]:
        """Ctrl+c ends the browsing meanwhile. Only the main thread can ask for that."""
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        before = {number: signal.signal(number, self._on_signal) for number in (signal.SIGINT, signal.SIGTERM)}
        try:
            yield
        finally:
            for number, handler in before.items():
                signal.signal(number, handler)

    def start(self, start_url: str | None = None) -> Path:
        """Opens the browser and records until the user is done. Returns the HAR's path."""
        from ..repl.ledger import active

        self._start_time = get_timestamp()
        in_session = active() is not None
        if in_session:
            print("browse the site, in as many tabs as you like · close the window when you are done · esc stops and keeps the capture")
        else:
            console.print(f" [dim]recording[/dim]  [white]{self.run_id}[/white]  [dim]{escape(self.prompt)}[/dim]")
            console.print(" [dim]close the window or press ctrl+c when you are done[/dim]\n")
        with contextlib.nullcontext() if in_session else self._signals():
            self._ended_by_stop = self._record(normalize_url(start_url) if start_url else None)
        if not self.har_path.exists():
            raise RuntimeError("the browser closed before its traffic could be saved")
        self._save_metadata()
        print("capture saved") if in_session else console.print(" [dim]capture saved[/dim]")
        if self._quits:
            sys.exit(0)
        return self.har_path

    def _record(self, start_url: str | None) -> bool:
        """Whether the browsing ended by stop()."""
        if self.own_chrome:
            print("Chrome may ask to allow remote debugging: click Allow. Only the new window is recorded")
            socket = user_chrome_socket()
            here = urlsplit(socket).hostname in ("127.0.0.1", "localhost", "::1")  # else the prompt stays on this machine
            window = WindowRecording(socket, own_chrome=True, prompt=self.prompt if here else "")
            return asyncio.run(window.record(start_url, self.har_path, self._stop, accept_within=ACCEPT_WITHIN))
        first_error = None
        if program := chrome_program():
            recording = None
            try:
                with OwnChrome(program, stop=self._stop) as address:
                    recording = WindowRecording(address, own_chrome=False, prompt=self.prompt)
                    return asyncio.run(recording.record(start_url, self.har_path, self._stop))
            except (OSError, RuntimeError, DevToolsError) as error:
                if self._stop.is_set() or (recording and recording.started) or self.har_path.exists():
                    raise
                first_error = error
        try:
            from .chromium import record

            return record(start_url, self.har_path, self._stop)
        except Exception as error:
            if first_error:
                raise first_error from error
            raise

    def _save_metadata(self) -> None:
        metadata = {
            "run_id": self.run_id,
            "prompt": self.prompt,
            "start_time": self._start_time,
            "end_time": get_timestamp(),
            "har_file": str(self.har_path),
        }
        self.metadata_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
