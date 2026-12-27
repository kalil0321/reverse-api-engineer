"""The copy of a client kept next to the user while it is written."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from ..runs.naming import FOLDER_NAME_WAIT, _slugify, generate_folder_name, safe_folder_name
from ..runs.sync import FileSyncWatcher, get_available_directory, has_files

if TYPE_CHECKING:
    from ..repl.ledger import Bridge
    from .base import BaseEngineer


class ClientSync:
    """Keeps ./scripts in step with the run's folder."""

    def __init__(self, engineer: BaseEngineer) -> None:
        self.engineer = engineer
        self.watcher: FileSyncWatcher | None = None
        self._naming: threading.Thread | None = None
        self._lock = threading.Lock()
        self._closed = False
        self.stopped = False  # the run was stopped: a name for its folder is no longer waited for
        self._session: Bridge | None = None
        self._unopened: str | None = None  # the folder of a run stopped before it wrote anything

    def folder_name(self) -> str:
        """The name of the run's copy under ./scripts or ./docs."""
        # A model is asked, outside any budget. Not for a session only opened, which is to cost nothing until it is
        # written to, nor for a run already stopped.
        paid = self.engineer.max_cost is None and not self.engineer.resume_session

        def wanted() -> bool:
            return not (self.is_closed() or self.was_stopped())

        if self.engineer.names_folder_with_claude and paid and wanted():
            name = generate_folder_name(self.engineer.prompt, sdk="claude", show_progress=False, wanted=wanted)
        else:
            name = _slugify(self.engineer.prompt)
        return safe_folder_name(name, self.engineer.run_id)

    def start(self) -> None:
        """Start real-time file sync if enabled. The run starts while its folder is named and opened, and what it
        writes first is copied once the folder opens. A copy that cannot be made is reported; the run goes on."""
        if not self.engineer.enable_sync:
            return
        self.was_stopped()  # the session is still there

        def name_then_open() -> None:
            try:
                name = self.folder_name()
                if self.is_closed():
                    return
                if self.was_stopped() and not has_files(self.engineer.scripts_dir):
                    self._unopened = name  # opened at the end, if the run still writes something
                elif local_dir := self.open(name):
                    self.engineer.ui.sync_started(str(local_dir))
            except Exception as e:
                self.failed(e)

        self._naming = threading.Thread(target=name_then_open, daemon=True)
        self._naming.start()

    def was_stopped(self) -> bool:
        from ..repl.ledger import active

        self._session = self._session or active()  # kept: it can be gone before the run is
        if self._session is not None and self._session.stopping:
            self.stopped = True
        return self.stopped

    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def local_root(self) -> Path:
        return Path.cwd() / ("docs" if self.engineer.output_mode == "docs" else "scripts")

    def failed(self, error: Exception) -> None:
        self.engineer.ui.sync_error(f"The run could not be copied to ./scripts: {error}")

    def open_watcher(self, base_name: str) -> tuple[FileSyncWatcher, Path]:
        """A started watcher on a folder of the run's own, with what the agent already wrote copied into it."""
        local_dir = get_available_directory(self.local_root(), base_name)

        def on_sync(message: str) -> None:
            self.engineer.ui.sync_flash(message)

        def on_error(message: str) -> None:
            self.engineer.ui.sync_error(message)

        watcher = FileSyncWatcher(
            source_dir=self.engineer.scripts_dir,
            dest_dir=local_dir,
            on_sync=on_sync,
            on_error=on_error,
            debounce_ms=500,
        )
        watcher.start()
        try:
            watcher.flush()
        except BaseException:
            watcher.stop()
            raise
        return watcher, local_dir

    def open(self, name: str) -> Path | None:
        """Opens the folder the run is copied to, unless the run ends meanwhile."""
        watcher, local_dir = self.open_watcher(name)
        with self._lock:
            if not self._closed:
                self.watcher, self.engineer.local_scripts_dir = watcher, local_dir
                return local_dir
        watcher.stop()
        return None

    def open_late(self, name: str) -> None:
        """For a run stopped before it wrote anything, which wrote something while it ended."""
        try:
            if has_files(self.engineer.scripts_dir):
                self.open(name)
        except Exception as e:
            self.failed(e)

    def stop(self) -> None:
        """Stop real-time file sync, once the folder it copies to has its name. The run's result waits for this, so a
        folder that is too slow to open is given up."""
        deadline = time.monotonic() + FOLDER_NAME_WAIT + 15
        if self._naming is not None:
            self._naming.join(timeout=FOLDER_NAME_WAIT + 15)
            self._naming = None
        name, self._unopened = self._unopened, None
        if name:
            late = threading.Thread(target=self.open_late, args=(name,), daemon=True)
            try:
                late.start()
            except RuntimeError as e:  # the system has no thread left
                self.failed(e)
            else:
                late.join(timeout=max(0.0, deadline - time.monotonic()))
        with self._lock:
            self._closed = True  # a folder that opens later stops at once
            watcher, self.watcher = self.watcher, None
        if watcher:
            try:
                watcher.stop()
            except Exception as e:
                self.engineer.ui.sync_error(f"Failed to stop sync watcher: {e}")

    def flush(self) -> None:
        """Flush pending sync events and ensure all files are synced locally. A folder still being named copies
        everything when it opens."""
        if self.watcher:
            self.watcher.flush()

    def status(self) -> dict | None:
        """Get current sync status."""
        if self.watcher:
            return self.watcher.get_status()
        return None
