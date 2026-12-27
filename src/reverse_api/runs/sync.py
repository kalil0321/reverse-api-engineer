"""Real-time file synchronization with watchdog."""

import hashlib
import os
import shutil
import stat
import tempfile
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from threading import Event, Lock, Thread
from typing import TypedDict

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer


def get_available_directory(base_path: Path, base_name: str) -> Path:
    """A new folder under ``base_path``, created here so no two runs ever share one: ``base_name``, or that name with
    a timestamp, and a number after it, when it is taken."""
    base_path.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    for name in (base_name, f"{base_name}_{timestamp}", *(f"{base_name}_{timestamp}_{n}" for n in range(2, 100))):
        target = base_path / name
        try:
            target.mkdir()
        except FileExistsError:
            continue
        return target
    raise FileExistsError(f"no free folder for {base_name} in {base_path}")


def _fingerprint(path: Path) -> tuple[int, int, str]:
    info = path.stat()
    with path.open("rb") as handle:
        return info.st_size, info.st_mtime_ns, hashlib.file_digest(handle, "sha256").hexdigest()


def _source_missing(path: Path) -> bool:
    # Path.exists() can also return False for an unreadable folder on Python 3.14.
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return True
    return False


def _resolves_within(path: Path, root: Path) -> bool:
    """Whether ``path`` resolves inside ``root``; one that cannot be resolved, through a symlink loop for one, does
    not."""
    try:
        return path.resolve().is_relative_to(root.resolve())
    except (OSError, RuntimeError):  # RuntimeError: a symlink loop, before Python 3.13
        return False


class PendingSyncEvent(TypedDict):
    time: float
    is_delete: bool


class SyncHandler(FileSystemEventHandler):
    """Handle file system events for syncing."""

    def __init__(
        self,
        source_dir: Path,
        dest_dir: Path,
        on_sync: Callable[[str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        debounce_ms: int = 500,
    ) -> None:
        self.source_dir = source_dir
        self.dest_dir = dest_dir
        self.on_sync = on_sync
        self.on_error = on_error
        self.debounce_ms = debounce_ms / 1000.0  # Convert to seconds
        self.pending_events: dict[str, PendingSyncEvent] = {}
        self.last_sync_time = 0.0
        # The files this handler copied, relative to both folders, with what each copy holds: the only files it may
        # replace or remove in the destination, and only while they are still that copy.
        self.copied: dict[Path, tuple[int, int, str]] = {}
        # The observer thread queues, the watcher thread and the engine's flush process.
        self._lock = Lock()

    def _relative(self, path: Path) -> Path:
        """``path`` within the watched folder. Events can name it by its resolved path (macOS /var is /private/var)."""
        try:
            return path.relative_to(self.source_dir)
        except ValueError:
            # Only the folders: a file that is itself a symlink stays the link, not its target.
            return (path.parent.resolve() / path.name).relative_to(self.source_dir.resolve())

    def _is_ignored_file(self, file_path: str) -> bool:
        """Check if a file should be ignored during sync."""
        path = Path(file_path)
        try:
            relative = self._relative(path)
        except ValueError:
            relative = path
        return _should_skip_path(relative)

    def _is_temporary_file(self, file_path: str) -> bool:
        """Backward-compatible helper for temporary/ignored sync paths."""
        return self._is_ignored_file(file_path)

    def on_created(self, event: FileSystemEvent) -> None:
        """Handle file creation."""
        if not event.is_directory and not self._is_ignored_file(os.fsdecode(event.src_path)):
            self._queue_sync(os.fsdecode(event.src_path))

    def on_modified(self, event: FileSystemEvent) -> None:
        """Handle file modification."""
        if not event.is_directory and not self._is_ignored_file(os.fsdecode(event.src_path)):
            self._queue_sync(os.fsdecode(event.src_path))

    def on_deleted(self, event: FileSystemEvent) -> None:
        """Handle file deletion."""
        if not event.is_directory and not self._is_ignored_file(os.fsdecode(event.src_path)):
            self._queue_sync(os.fsdecode(event.src_path), is_delete=True)

    def on_moved(self, event: FileSystemEvent) -> None:
        """Handle a rename: editors and agents often write a temporary file and rename it over the real one."""
        if event.is_directory:
            return  # its files are reported one by one
        source, dest = os.fsdecode(event.src_path), os.fsdecode(event.dest_path)
        if not self._is_ignored_file(source):
            self._queue_sync(source, is_delete=True)
        if not self._is_ignored_file(dest):
            self._queue_sync(dest)

    def _queue_sync(self, file_path: str, is_delete: bool = False) -> None:
        """Queue a file for syncing with debouncing."""
        with self._lock:
            self.pending_events[file_path] = {
                "time": time.time(),
                "is_delete": is_delete,
            }

    def process_pending(self, *, everything: bool = False) -> None:
        """Process pending sync events (debounced), or all of them once no more can come."""
        with self._lock:
            current_time = time.time()
            to_sync = []

            # Find events that have passed the debounce period
            for file_path, event_data in list(self.pending_events.items()):
                if everything or current_time - event_data["time"] >= self.debounce_ms:
                    to_sync.append((file_path, event_data["is_delete"]))
                    del self.pending_events[file_path]

            # Sync the files
            for file_path, is_delete in to_sync:
                try:
                    self._sync_file(file_path, is_delete and _source_missing(Path(file_path)))
                except Exception as e:
                    if self.on_error:
                        self.on_error(f"Error syncing {Path(file_path).name}: {str(e)}")

    @property
    def file_count(self) -> int:
        return len(self.copied)

    def keep(self, relative: Path) -> None:
        """Records the copy just made at ``relative``."""
        self.copied[relative] = _fingerprint(self.dest_dir / relative)

    def _is_own_copy(self, relative: Path) -> bool:
        """Whether the destination file at ``relative`` is still the copy this handler made, in the destination."""
        dest = self.dest_dir / relative
        recorded = self.copied.get(relative)
        if recorded is None or not _resolves_within(dest.parent, self.dest_dir):
            return False
        return stat.S_ISREG(dest.lstat().st_mode) and _fingerprint(dest) == recorded

    def make_copy(self, relative: Path) -> bool:
        """Copies the source file at ``relative``, unless it is a link or reached through one out of the watched
        folder, or the copy would replace a file that is not this handler's unchanged copy or go through a link out of
        the destination. True once copied."""
        source, dest = self.source_dir / relative, self.dest_dir / relative
        try:
            if not stat.S_ISREG(source.lstat().st_mode) or not _resolves_within(source.parent, self.source_dir):
                return False
            if not _resolves_within(dest.parent, self.dest_dir):
                return False
            if os.path.lexists(dest) and not self._is_own_copy(relative):
                return False
            dest.parent.mkdir(parents=True, exist_ok=True)
            # Written aside, then moved in: a copy that fails halfway leaves no partial file to block the next one.
            handle, temp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
            os.close(handle)
            try:
                shutil.copy2(source, temp)
                os.replace(temp, dest)
            finally:
                Path(temp).unlink(missing_ok=True)
            self.keep(relative)
        except FileNotFoundError:
            # Deleted while being copied
            return False
        return True

    def remove_copy(self, relative: Path) -> bool:
        """Removes this handler's copy at ``relative``, unless the file there is no longer it: another file, a changed
        one, or one reached through a link out of the destination is left alone."""
        removed = False
        try:
            if self._is_own_copy(relative):
                (self.dest_dir / relative).unlink()
                removed = True
        except FileNotFoundError:
            pass
        except OSError:
            return False
        self.copied.pop(relative, None)
        return removed

    def _sync_file(self, source_path: str, is_delete: bool = False) -> None:
        """Sync a single file from source to destination."""
        source = Path(source_path)
        relative = self._relative(source)

        if not (self.remove_copy(relative) if is_delete else self.make_copy(relative)):
            return

        # Update last sync time
        self.last_sync_time = time.time()

        # Notify of sync
        if self.on_sync:
            action = "Deleted" if is_delete else "Synced"
            self.on_sync(f"{action} {source.name}")


class FileSyncWatcher:
    """Watch a directory and sync files in real-time."""

    def __init__(
        self,
        source_dir: Path,
        dest_dir: Path,
        on_sync: Callable[[str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        debounce_ms: int = 500,
    ) -> None:
        self.source_dir = source_dir
        self.dest_dir = dest_dir
        self.debounce_ms = debounce_ms

        # Create handler
        self.handler = SyncHandler(
            source_dir=source_dir,
            dest_dir=dest_dir,
            on_sync=on_sync,
            on_error=on_error,
            debounce_ms=debounce_ms,
        )

        # Create observer
        self.observer = Observer()
        self.observer.schedule(self.handler, str(source_dir), recursive=True)

        # Thread control
        self.stop_event = Event()
        self.process_thread: Thread | None = None

    def start(self) -> None:
        """Start watching and syncing."""
        # Ensure destination exists
        self.dest_dir.mkdir(parents=True, exist_ok=True)

        # Start observer
        self.observer.start()

        # Start processing thread for debouncing
        self.process_thread = Thread(target=self._process_loop, daemon=True)
        self.process_thread.start()

    def stop(self) -> None:
        """Stop watching and syncing."""
        self.stop_event.set()
        # On macOS, stopping a watch that has not quite begun can wait for ever.
        stopper = Thread(target=self.observer.stop, daemon=True)
        stopper.start()
        stopper.join(timeout=2)
        self.observer.join(timeout=2)

        if self.process_thread:
            self.process_thread.join(timeout=2)

        # No event can come any more: what still waits for its debounce is synced now, deletions included.
        self.handler.process_pending(everything=True)

        # Perform final sync of all existing files to ensure nothing is missed
        self._final_sync()
        self._drop_deleted()

    def flush(self) -> None:
        """Process pending events and reconcile existing and deleted files without stopping the watcher."""
        self.handler.process_pending(everything=True)
        self._final_sync()
        self._drop_deleted()

    def _process_loop(self) -> None:
        """Background loop to process pending sync events."""
        while not self.stop_event.is_set():
            self.handler.process_pending()
            time.sleep(0.1)  # Check every 100ms

    def _final_sync(self) -> None:
        """Perform a final sync of all existing files in source directory."""
        if not self.source_dir.exists():
            return

        with self.handler._lock:
            for item in self.source_dir.rglob("*"):
                if not item.is_file():
                    continue
                relative = item.relative_to(self.source_dir)
                if _should_skip_path(relative):
                    continue
                dest = self.dest_dir / relative

                # Only sync if destination doesn't exist or is older
                try:
                    if not dest.exists() or item.stat().st_mtime > dest.stat().st_mtime:
                        if self.handler.make_copy(relative) and self.handler.on_sync:
                            self.handler.on_sync(f"Synced {item.name}")
                except OSError:
                    # File was deleted or inaccessible, skip silently
                    pass

    def _drop_deleted(self) -> None:
        """Remove unchanged copies of deleted files even if the observer has yet to report them."""
        with self.handler._lock:
            for relative in sorted(self.handler.copied):
                try:
                    missing = _source_missing(self.source_dir / relative)
                except OSError as e:
                    if self.handler.on_error:
                        self.handler.on_error(f"Error checking {relative}: {e}")
                    continue
                if missing:
                    self.handler.remove_copy(relative)

    def get_status(self) -> dict:
        """Get current sync status."""
        if not self.observer.is_alive():
            return {
                "active": False,
                "error": "Observer stopped",
            }

        seconds_since_sync = time.time() - self.handler.last_sync_time if self.handler.last_sync_time > 0 else 0

        return {
            "active": True,
            "last_sync": f"{int(seconds_since_sync)}s ago" if self.handler.last_sync_time > 0 else "never",
            "file_count": self.handler.file_count,
        }


def has_files(source_dir: Path) -> bool:
    """Whether there is something to copy."""
    return any(item.is_file() and not item.is_symlink() and not _should_skip_path(item.relative_to(source_dir)) for item in source_dir.rglob("*"))


def _should_skip_path(relative_path: Path) -> bool:
    """Check if a relative path should be skipped during sync.

    Checks for ignored directories (node_modules, __pycache__) and
    temporary file patterns (.tmp, .swp, ~-prefixed).
    """
    name = relative_path.name

    # Check for ignored directories
    skip_dirs = {"node_modules", "__pycache__", ".cc-writes"}  # the last one is Claude Code's own
    if skip_dirs & set(relative_path.parts):
        return True

    # Check for temporary file patterns
    if name.endswith(".tmp") or ".tmp." in name:
        return True
    if name.startswith(".") and name.endswith(".swp"):
        return True
    if name.startswith("~"):
        return True

    return False


def _is_link(st: os.stat_result) -> bool:
    """A symlink, or on Windows any reparse point, a junction included."""
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _is_real_dir(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and not _is_link(st)


def sync_directory_once(source_dir: Path, dest_dir: Path) -> Path:
    """
    Perform a one-time sync of a directory.

    If dest_dir already exists and is not empty, finds an available
    directory with _iter{i} suffix instead of overwriting.
    """
    # Extract base path and name from dest_dir
    base_path = dest_dir.parent
    base_name = dest_dir.name

    # Get available directory (won't overwrite existing non-empty dirs)
    final_dest_dir = get_available_directory(base_path, base_name)
    final_dest_dir.mkdir(parents=True, exist_ok=True)

    if not _is_real_dir(source_dir):
        return final_dest_dir

    for root, dirnames, filenames in os.walk(source_dir, followlinks=False):
        root_path = Path(root)
        dirnames[:] = [
            d
            for d in dirnames
            if not _should_skip_path((root_path / d).relative_to(source_dir))
            and _is_real_dir(root_path / d)
            and _resolves_within(root_path / d, source_dir)
        ]
        for filename in filenames:
            item = root_path / filename
            relative = item.relative_to(source_dir)
            if _should_skip_path(relative):
                continue
            try:
                st = item.lstat()
            except FileNotFoundError:
                continue
            dest = final_dest_dir / relative
            if (
                _is_link(st)
                or not stat.S_ISREG(st.st_mode)
                or not _resolves_within(item.parent, source_dir)
                or not _resolves_within(dest.parent, final_dest_dir)
            ):
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(item, dest, follow_symlinks=False)
            except FileNotFoundError:
                continue

    return final_dest_dir
