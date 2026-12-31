"""Tests for runs/sync.py - File synchronization."""

import os
import shutil
import threading
import time
import venv
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from watchdog.events import FileCreatedEvent, FileDeletedEvent, FileModifiedEvent, FileMovedEvent

from reverse_api.runs.sync import (
    FileSyncWatcher,
    SyncHandler,
    get_available_directory,
    sync_directory_once,
)
from tests.fake_secrets import fake_secret


class TestGetAvailableDirectory:
    """Test get_available_directory function."""

    def test_nonexistent_directory(self, tmp_path):
        """Returns target dir when it doesn't exist."""
        result = get_available_directory(tmp_path, "test_dir")
        assert result == tmp_path / "test_dir"

    def test_an_existing_folder_is_never_shared_even_empty(self, tmp_path):
        """Another run may have just made it: each run gets a folder it created."""
        target = tmp_path / "test_dir"
        target.mkdir()
        first, second = get_available_directory(tmp_path, "test_dir"), get_available_directory(tmp_path, "test_dir")
        assert len({target, first, second}) == 3 and first.is_dir() and second.is_dir()

    def test_non_empty_directory(self, tmp_path):
        """Returns timestamped dir when target is non-empty."""
        target = tmp_path / "test_dir"
        target.mkdir()
        (target / "file.txt").write_text("content")
        result = get_available_directory(tmp_path, "test_dir")
        assert result != target
        assert str(result).startswith(str(tmp_path / "test_dir_"))


class TestSyncHandler:
    """Test SyncHandler class."""

    def test_init(self, tmp_path):
        """Handler initializes correctly."""
        source = tmp_path / "source"
        dest = tmp_path / "dest"
        handler = SyncHandler(source, dest, debounce_ms=100)
        assert handler.source_dir == source
        assert handler.dest_dir == dest
        assert handler.file_count == 0

    def test_is_temporary_file(self, tmp_path):
        """Temporary files are detected."""
        handler = SyncHandler(tmp_path, tmp_path)
        assert handler._is_temporary_file("/path/to/file.tmp") is True
        assert handler._is_temporary_file("/path/to/.file.swp") is True
        assert handler._is_temporary_file("/path/__pycache__/file.pyc") is True
        assert handler._is_temporary_file("/path/to/~temp") is True
        assert handler._is_temporary_file("/path/to/file.py") is False
        assert handler._is_temporary_file("/path/to/file.txt") is False

    def test_a_symlinked_folder_syncs_events_named_by_the_real_path(self, tmp_path):
        """macOS reports /private/var/... for a folder watched as /var/...."""
        real = tmp_path / "real"
        real.mkdir()
        try:
            (tmp_path / "link").symlink_to(real, target_is_directory=True)
        except OSError:
            pytest.skip("symlinks need extra rights here")
        source, dest = tmp_path / "link", tmp_path / "dest"
        (real / "api_client.py").write_text("x = 1\n", encoding="utf-8")
        handler = SyncHandler(source, dest)
        handler._sync_file(str((real / "api_client.py").resolve()))
        assert (dest / "api_client.py").read_text(encoding="utf-8") == "x = 1\n"

    def test_a_file_that_is_a_symlink_syncs_as_itself_not_its_target(self, tmp_path):
        real = tmp_path / "real"
        real.mkdir()
        try:
            (tmp_path / "link").symlink_to(real, target_is_directory=True)
            (real / "alias.py").symlink_to(tmp_path / "elsewhere.py")
        except OSError:
            pytest.skip("symlinks need extra rights here")
        handler = SyncHandler(tmp_path / "link", tmp_path / "dest")
        # The event names the file by its real folder; the file itself must not be followed to its target.
        assert handler._relative(real.resolve() / "alias.py") == Path("alias.py")

    def test_is_temporary_file_tmp_in_middle(self, tmp_path):
        """Files with .tmp. in the middle are temporary."""
        handler = SyncHandler(tmp_path, tmp_path)
        assert handler._is_temporary_file("/path/to/file.tmp.bak") is True

    def test_queue_sync(self, tmp_path):
        """Queue sync adds to pending events."""
        handler = SyncHandler(tmp_path, tmp_path, debounce_ms=100)
        handler._queue_sync("/path/to/file.py")
        assert "/path/to/file.py" in handler.pending_events

    def test_queue_sync_delete(self, tmp_path):
        """Queue sync marks deletion."""
        handler = SyncHandler(tmp_path, tmp_path, debounce_ms=100)
        handler._queue_sync("/path/to/file.py", is_delete=True)
        assert handler.pending_events["/path/to/file.py"]["is_delete"] is True

    def test_on_created(self, tmp_path):
        """on_created queues non-temporary files."""
        handler = SyncHandler(tmp_path, tmp_path, debounce_ms=0)
        event = MagicMock()
        event.is_directory = False
        event.src_path = str(tmp_path / "file.py")
        handler.on_created(event)
        assert str(tmp_path / "file.py") in handler.pending_events

    def test_on_created_skips_directory(self, tmp_path):
        """on_created skips directories."""
        handler = SyncHandler(tmp_path, tmp_path, debounce_ms=0)
        event = MagicMock()
        event.is_directory = True
        event.src_path = str(tmp_path / "subdir")
        handler.on_created(event)
        assert len(handler.pending_events) == 0

    def test_on_created_skips_temp_files(self, tmp_path):
        """on_created skips temporary files."""
        handler = SyncHandler(tmp_path, tmp_path, debounce_ms=0)
        event = MagicMock()
        event.is_directory = False
        event.src_path = str(tmp_path / "file.tmp")
        handler.on_created(event)
        assert len(handler.pending_events) == 0

    def test_on_modified(self, tmp_path):
        """on_modified queues non-temporary files."""
        handler = SyncHandler(tmp_path, tmp_path, debounce_ms=0)
        event = MagicMock()
        event.is_directory = False
        event.src_path = str(tmp_path / "file.py")
        handler.on_modified(event)
        assert str(tmp_path / "file.py") in handler.pending_events

    def test_on_deleted(self, tmp_path):
        """on_deleted queues deletion."""
        handler = SyncHandler(tmp_path, tmp_path, debounce_ms=0)
        event = MagicMock()
        event.is_directory = False
        event.src_path = str(tmp_path / "file.py")
        handler.on_deleted(event)
        assert handler.pending_events[str(tmp_path / "file.py")]["is_delete"] is True

    def test_byte_paths_sync_and_delete_files(self, tmp_path):
        """Watchdog can supply bytes; preserve non-ASCII paths through all events."""
        source = tmp_path / "source"
        dest = tmp_path / "dest"
        source.mkdir()
        dest.mkdir()
        src_file = source / "café.py"
        src_file.write_text("initial")
        path_bytes = os.fsencode(src_file)
        handler = SyncHandler(source, dest, debounce_ms=0)

        handler.on_created(FileCreatedEvent(path_bytes))
        handler.process_pending()
        assert (dest / src_file.name).read_text() == "initial"

        src_file.write_text("updated")
        handler.on_modified(FileModifiedEvent(path_bytes))
        handler.process_pending()
        assert (dest / src_file.name).read_text() == "updated"

        src_file.unlink()
        handler.on_deleted(FileDeletedEvent(path_bytes))
        handler.process_pending()
        assert not (dest / src_file.name).exists()

    def test_process_pending_syncs_files(self, tmp_path):
        """process_pending syncs ready files."""
        source = tmp_path / "source"
        dest = tmp_path / "dest"
        source.mkdir()
        dest.mkdir()

        # Create a source file
        src_file = source / "test.py"
        src_file.write_text("content")

        on_sync = MagicMock()
        handler = SyncHandler(source, dest, on_sync=on_sync, debounce_ms=0)
        handler._queue_sync(str(src_file))
        handler.process_pending()

        assert (dest / "test.py").exists()
        assert (dest / "test.py").read_text() == "content"
        on_sync.assert_called_once()

    def test_process_pending_runs_one_caller_at_a_time(self, tmp_path):
        """The watcher thread and a flush from the engine must not process the same events together."""
        import threading

        source = tmp_path / "source"
        source.mkdir()
        (source / "a.py").write_text("a")
        handler = SyncHandler(source, tmp_path / "dest", debounce_ms=0)
        syncing, release = threading.Event(), threading.Event()
        real_sync = handler._sync_file

        def slow_sync(path, is_delete=False):
            syncing.set()
            release.wait(5)
            real_sync(path, is_delete)

        handler._sync_file = slow_sync
        handler._queue_sync(str(source / "a.py"))
        first = threading.Thread(target=handler.process_pending)
        first.start()
        assert syncing.wait(5)
        second = threading.Thread(target=handler.process_pending)
        second.start()
        second.join(0.2)
        try:
            assert second.is_alive(), "a second caller ran while the first was still syncing"
        finally:
            release.set()
            first.join(5)
            second.join(5)
        assert (tmp_path / "dest" / "a.py").read_text() == "a"

    def test_process_pending_deletes_the_copies_it_made(self, tmp_path):
        """A deletion removes the handler's own copy, and nothing it did not copy or that changed since."""
        source = tmp_path / "source"
        dest = tmp_path / "dest"
        source.mkdir()
        dest.mkdir()
        handler = SyncHandler(source, dest, debounce_ms=0)
        for name in ("test.py", "edited.py"):
            (source / name).write_text("content")
            handler._queue_sync(str(source / name))
        handler.process_pending()
        (dest / "edited.py").write_text("the user changed it")
        (dest / "notes.txt").write_text("the user's own")

        for name in ("test.py", "edited.py", "notes.txt"):
            (source / name).unlink(missing_ok=True)
            handler._queue_sync(str(source / name), is_delete=True)
        handler.process_pending()

        assert sorted(p.name for p in dest.iterdir()) == ["edited.py", "notes.txt"]

    def test_a_deletion_never_follows_a_link_out_of_the_destination(self, tmp_path):
        source, dest, elsewhere = tmp_path / "source", tmp_path / "dest", tmp_path / "elsewhere"
        for folder in (source / "pkg", dest, elsewhere):
            folder.mkdir(parents=True)
        handler = SyncHandler(source, dest, debounce_ms=0)
        (source / "pkg" / "settings.json").write_text("{}")
        handler._queue_sync(str(source / "pkg" / "settings.json"))
        handler.process_pending()
        (elsewhere / "settings.json").write_bytes((dest / "pkg" / "settings.json").read_bytes())
        shutil.copystat(dest / "pkg" / "settings.json", elsewhere / "settings.json")
        shutil.rmtree(dest / "pkg")
        try:
            (dest / "pkg").symlink_to(elsewhere, target_is_directory=True)
        except OSError:
            pytest.skip("this system does not allow symlinks here")

        (source / "pkg" / "settings.json").unlink()
        handler._queue_sync(str(source / "pkg" / "settings.json"), is_delete=True)
        handler.process_pending()

        assert (elsewhere / "settings.json").exists()

    def test_process_pending_handles_missing_source(self, tmp_path):
        """process_pending handles missing source file gracefully."""
        source = tmp_path / "source"
        dest = tmp_path / "dest"
        source.mkdir()
        dest.mkdir()

        handler = SyncHandler(source, dest, debounce_ms=0)
        handler._queue_sync(str(source / "nonexistent.py"))
        handler.process_pending()  # Should not raise

    def test_process_pending_calls_on_error(self, tmp_path):
        """process_pending calls on_error callback on failure."""
        source = tmp_path / "source"
        dest = tmp_path / "dest"
        source.mkdir()
        dest.mkdir()

        on_error = MagicMock()
        handler = SyncHandler(source, dest, on_error=on_error, debounce_ms=0)

        # Create source file
        src_file = source / "test.py"
        src_file.write_text("content")

        # Force an error by making _sync_file raise
        handler._queue_sync(str(src_file))
        with patch.object(handler, "_sync_file", side_effect=Exception("write failed")):
            handler.process_pending()
        on_error.assert_called_once()
        assert "write failed" in on_error.call_args[0][0]

    def test_sync_file_tracks_count(self, tmp_path):
        """Syncing files increments file_count."""
        source = tmp_path / "source"
        dest = tmp_path / "dest"
        source.mkdir()
        dest.mkdir()

        handler = SyncHandler(source, dest, debounce_ms=0)
        src_file = source / "test.py"
        src_file.write_text("content")

        handler._sync_file(str(src_file))
        assert handler.file_count == 1
        assert handler.last_sync_time > 0

    def test_sync_file_delete_decrements_count(self, tmp_path):
        """Deleting synced files decrements file_count."""
        source = tmp_path / "source"
        dest = tmp_path / "dest"
        source.mkdir()
        dest.mkdir()

        handler = SyncHandler(source, dest, debounce_ms=0)
        src_file = source / "test.py"
        src_file.write_text("content")

        # Sync then delete
        handler._sync_file(str(src_file))
        assert handler.file_count == 1

        handler._sync_file(str(src_file), is_delete=True)
        assert handler.file_count == 0

    def test_sync_file_delete_nonexistent(self, tmp_path):
        """Deleting nonexistent dest file is safe."""
        source = tmp_path / "source"
        dest = tmp_path / "dest"
        source.mkdir()
        dest.mkdir()

        handler = SyncHandler(source, dest, debounce_ms=0)
        handler._sync_file(str(source / "nonexistent.py"), is_delete=True)

    def test_debounce_skips_recent_events(self, tmp_path):
        """Events within debounce period are skipped."""
        source = tmp_path / "source"
        dest = tmp_path / "dest"
        source.mkdir()
        dest.mkdir()

        handler = SyncHandler(source, dest, debounce_ms=5000)  # 5 second debounce
        src_file = source / "test.py"
        src_file.write_text("content")

        handler._queue_sync(str(src_file))
        handler.process_pending()

        # File should NOT have been synced yet (debounce not expired)
        assert not (dest / "test.py").exists()


class TestSyncDirectoryOnce:
    """Test sync_directory_once function."""

    def test_sync_files(self, tmp_path):
        """Sync copies all files."""
        source = tmp_path / "source"
        dest = tmp_path / "dest"
        source.mkdir()

        (source / "a.py").write_text("content_a")
        (source / "b.py").write_text("content_b")

        result_dir = sync_directory_once(source, dest)
        assert (result_dir / "a.py").read_text() == "content_a"
        assert (result_dir / "b.py").read_text() == "content_b"

    def test_sync_nested_files(self, tmp_path):
        """Sync copies nested directory structure."""
        source = tmp_path / "source"
        dest = tmp_path / "dest"
        source.mkdir()
        (source / "sub").mkdir()
        (source / "sub" / "file.py").write_text("nested")

        result_dir = sync_directory_once(source, dest)
        assert (result_dir / "sub" / "file.py").read_text() == "nested"

    def test_sync_avoids_overwrite(self, tmp_path):
        """Sync doesn't overwrite existing non-empty destination."""
        source = tmp_path / "source"
        dest = tmp_path / "dest"
        source.mkdir()
        dest.mkdir()
        (dest / "existing.txt").write_text("existing")
        (source / "new.py").write_text("new content")

        result_dir = sync_directory_once(source, dest)
        # Should create a new directory with timestamp
        assert result_dir != dest
        assert (result_dir / "new.py").read_text() == "new content"
        # Original should still exist
        assert (dest / "existing.txt").exists()


class TestFileSyncWatcher:
    """Test FileSyncWatcher class."""

    def test_init(self, tmp_path):
        """Watcher initializes correctly."""
        source = tmp_path / "source"
        dest = tmp_path / "dest"
        source.mkdir()
        dest.mkdir()

        watcher = FileSyncWatcher(source, dest)
        assert watcher.source_dir == source
        assert watcher.dest_dir == dest

    def test_start_and_stop(self, tmp_path):
        """Watcher can start and stop."""
        source = tmp_path / "source"
        dest = tmp_path / "dest"
        source.mkdir()
        dest.mkdir()

        watcher = FileSyncWatcher(source, dest, debounce_ms=100)
        watcher.start()
        time.sleep(0.2)
        watcher.stop()

    def test_stopping_syncs_at_once_what_was_still_waiting(self, tmp_path):
        source, dest = tmp_path / "source", tmp_path / "dest"
        source.mkdir()
        (source / "old.py").write_text("old")
        (dest).mkdir()
        watcher = FileSyncWatcher(source, dest, debounce_ms=60_000)  # nothing would leave before its debounce
        watcher.start()
        watcher.flush()
        (source / "api_client.py").write_text("print('jobs')\n")
        (source / "old.py").unlink()
        watcher.handler._queue_sync(str(source / "old.py"), is_delete=True)

        started = time.monotonic()
        watcher.stop()

        assert time.monotonic() - started < 10
        assert (dest / "api_client.py").read_text() == "print('jobs')\n"
        assert not (dest / "old.py").exists()

    def test_a_file_deleted_just_before_the_stop_leaves_the_copy_too_and_nothing_else(self, tmp_path):
        source, dest = tmp_path / "source", tmp_path / "dest"
        source.mkdir()
        dest.mkdir()
        (dest / "notes.txt").write_text("the user's own")
        watcher = FileSyncWatcher(source, dest, debounce_ms=50)
        watcher.start()
        (source / "old.py").write_text("old")
        watcher.flush()
        assert (dest / "old.py").exists()

        (source / "old.py").unlink()
        watcher.stop()  # at once: the observer may never deliver the deletion

        assert not (dest / "old.py").exists()
        assert (dest / "notes.txt").read_text() == "the user's own"

    def test_flush_removes_a_copy_when_no_deletion_event_has_arrived(self, tmp_path: Path) -> None:
        """Flush removes stale copies before the observer reports the deletion, without touching user files."""
        source, dest = tmp_path / "source", tmp_path / "dest"
        package = source / "package"
        package.mkdir(parents=True)
        (package / "old.py").write_text("old", encoding="utf-8")
        (package / "edited.py").write_text("orig", encoding="utf-8")
        dest.mkdir()
        (dest / "notes.txt").write_text("the user's own", encoding="utf-8")
        watcher = FileSyncWatcher(source, dest, debounce_ms=60_000)
        watcher.flush()
        copy = dest / "package" / "old.py"
        edited = dest / "package" / "edited.py"
        assert copy.exists()
        edited.write_text("user edit", encoding="utf-8")

        shutil.rmtree(package)
        watcher.handler._queue_sync(str(package / "old.py"), is_delete=True)
        watcher.flush()

        assert not copy.exists()
        assert edited.read_text(encoding="utf-8") == "user edit"
        assert (dest / "notes.txt").read_text(encoding="utf-8") == "the user's own"

        # Recreating the file after flush must not be wiped by a stale debounced deletion.
        package.mkdir()
        (package / "old.py").write_text("recreated", encoding="utf-8")
        watcher.flush()
        watcher.handler.process_pending(everything=True)
        assert copy.read_text(encoding="utf-8") == "recreated"

    def test_a_watch_that_never_stops_does_not_hold_the_run(self, tmp_path, monkeypatch):
        source, dest = tmp_path / "source", tmp_path / "dest"
        source.mkdir()
        dest.mkdir()
        watcher = FileSyncWatcher(source, dest, debounce_ms=50)
        watcher.start()
        (source / "new.py").write_text("new")
        release, real_stop = threading.Event(), watcher.observer.stop
        monkeypatch.setattr(watcher.observer, "stop", release.wait)
        done = threading.Thread(target=watcher.stop, daemon=True)
        done.start()
        done.join(timeout=20)
        try:
            assert not done.is_alive() and (dest / "new.py").exists()
        finally:
            release.set()
            real_stop()

    def test_get_status_before_start(self, tmp_path):
        """Status before starting shows observer not alive."""
        source = tmp_path / "source"
        dest = tmp_path / "dest"
        source.mkdir()
        dest.mkdir()

        watcher = FileSyncWatcher(source, dest)
        status = watcher.get_status()
        assert status["active"] is False

    def test_get_status_while_running(self, tmp_path):
        """Status while running shows active."""
        source = tmp_path / "source"
        dest = tmp_path / "dest"
        source.mkdir()
        dest.mkdir()

        watcher = FileSyncWatcher(source, dest, debounce_ms=100)
        watcher.start()
        try:
            time.sleep(0.2)
            status = watcher.get_status()
            assert status["active"] is True
            assert status["last_sync"] == "never"
            assert status["file_count"] == 0
        finally:
            watcher.stop()

    def test_final_sync(self, tmp_path):
        """Final sync copies all files on stop."""
        source = tmp_path / "source"
        dest = tmp_path / "dest"
        source.mkdir()
        dest.mkdir()

        # Create file before starting
        (source / "pre_existing.py").write_text("content")

        watcher = FileSyncWatcher(source, dest, debounce_ms=100)
        watcher.start()
        time.sleep(0.2)
        watcher.stop()

        # Final sync should have copied the file
        assert (dest / "pre_existing.py").exists()

    def test_renames_are_synced_while_watching(self, tmp_path):
        """A file written aside and renamed into place arrives, and a renamed file leaves no copy under its old name."""
        source, dest = tmp_path / "source", tmp_path / "dest"
        source.mkdir()
        watcher = FileSyncWatcher(source, dest, debounce_ms=50)

        def wait_for(names):
            deadline = time.time() + 5
            while time.time() < deadline and {p.name for p in dest.iterdir()} != names:
                time.sleep(0.05)
            assert {p.name for p in dest.iterdir()} == names

        watcher.start()
        try:
            (source / "old.py").write_text("1")
            wait_for({"old.py"})
            (source / "client.py.tmp.1").write_text("2")
            os.replace(source / "client.py.tmp.1", source / "client.py")
            os.replace(source / "old.py", source / "new.py")
            wait_for({"client.py", "new.py"})
        finally:
            watcher.stop()
        assert {p.name for p in dest.iterdir()} == {"client.py", "new.py"}


def test_a_copy_replaced_by_other_content_of_the_same_size_and_time_is_kept(tmp_path):
    source, dest = tmp_path / "source", tmp_path / "dest"
    source.mkdir()
    dest.mkdir()
    handler = SyncHandler(source, dest, debounce_ms=0)
    (source / "api_client.py").write_text("print('a')")
    handler._queue_sync(str(source / "api_client.py"))
    handler.process_pending()
    copy = dest / "api_client.py"
    when = copy.stat()
    copy.write_text("print('b')")  # the user's own version, same length
    os.utime(copy, ns=(when.st_atime_ns, when.st_mtime_ns))

    (source / "api_client.py").unlink()
    handler._queue_sync(str(source / "api_client.py"), is_delete=True)
    handler.process_pending()

    assert copy.read_text() == "print('b')"


def _symlink(link, target, **kwargs):
    try:
        link.symlink_to(target, **kwargs)
    except OSError:
        pytest.skip("this system does not allow symlinks here")


def _folders(tmp_path):
    source, dest = tmp_path / "source", tmp_path / "dest"
    source.mkdir()
    dest.mkdir()
    return source, dest


def _newer(path):
    later = path.stat().st_mtime + 10
    os.utime(path, (later, later))


def test_flush_removes_a_copy_without_a_queued_event(tmp_path):
    source, dest = _folders(tmp_path)
    watcher = FileSyncWatcher(source, dest)
    (source / "old.py").write_text("old")
    watcher.flush()
    assert (dest / "old.py").exists()

    (source / "old.py").unlink()
    watcher.flush()
    assert not (dest / "old.py").exists()


def test_flush_retries_failed_deletions_only_for_unchanged_copies(tmp_path):
    source, dest = _folders(tmp_path)
    watcher = FileSyncWatcher(source, dest)
    (source / ".env").write_text(fake_secret())
    (source / "edited.py").write_text("original")
    watcher.flush()
    (source / ".env").unlink()
    (source / "edited.py").unlink()

    with patch.object(Path, "unlink", side_effect=PermissionError("in use")):
        watcher.flush()
    assert (dest / ".env").exists()
    assert watcher.handler.file_count == 2

    (dest / "edited.py").write_text("user edit")
    watcher.flush()
    assert not (dest / ".env").exists()
    assert (dest / "edited.py").read_text() == "user edit"
    assert watcher.handler.file_count == 0


def test_pending_deletion_syncs_a_recreated_source_without_replacing_user_files(tmp_path):
    source, dest = _folders(tmp_path)
    synced = []
    watcher = FileSyncWatcher(source, dest, on_sync=synced.append)
    (source / "client.py").write_text("original")
    (source / "edited.py").write_text("original")
    watcher.flush()
    synced.clear()
    (dest / "edited.py").write_text("user edit")
    (dest / "notes.txt").write_text("user notes")

    for name in ("client.py", "edited.py", "notes.txt"):
        path = source / name
        path.unlink(missing_ok=True)
        watcher.handler.on_deleted(FileDeletedEvent(str(path)))
        path.write_text("recreated")
    watcher.handler.process_pending(everything=True)

    assert synced == ["Synced client.py"]
    assert (dest / "client.py").read_text() == "recreated"
    assert (dest / "edited.py").read_text() == "user edit"
    assert (dest / "notes.txt").read_text() == "user notes"


def test_flush_reports_an_unreadable_source_and_checks_the_other_copies(tmp_path, monkeypatch):
    source, dest = _folders(tmp_path)
    errors = []
    watcher = FileSyncWatcher(source, dest, on_error=errors.append)
    blocked = source / "blocked.py"
    blocked.write_text("original")
    (source / "old.py").write_text("old")
    watcher.flush()
    blocked.unlink()
    (source / "old.py").unlink()
    real_stat = Path.stat

    def unreadable(path, **kwargs):
        if path == blocked:
            raise PermissionError("access denied")
        return real_stat(path, **kwargs)

    monkeypatch.setattr(Path, "stat", unreadable)
    watcher.flush()
    assert (dest / "blocked.py").read_text() == "original"
    assert len(errors) == 1 and "blocked.py" in errors[0] and "access denied" in errors[0]
    assert not (dest / "old.py").exists()
    assert watcher.handler.file_count == 1


def test_a_copy_never_replaces_a_file_the_watcher_did_not_copy(tmp_path):
    source, dest = _folders(tmp_path)
    (dest / "new.py").write_text("the user's own")
    (source / "old.py").write_text("agent")
    os.replace(source / "old.py", source / "new.py")
    _newer(source / "new.py")
    watcher = FileSyncWatcher(source, dest, debounce_ms=0)
    watcher.handler.on_moved(FileMovedEvent(str(source / "old.py"), str(source / "new.py")))
    watcher.flush()  # the event, then the full pass
    assert (dest / "new.py").read_text() == "the user's own"


def test_a_copy_changed_since_the_watcher_made_it_is_not_replaced(tmp_path):
    source, dest = _folders(tmp_path)
    watcher = FileSyncWatcher(source, dest, debounce_ms=0)
    (source / "api_client.py").write_text("v1")
    watcher.flush()
    (dest / "api_client.py").write_text("the user's edit")
    (source / "api_client.py").write_text("v2")
    _newer(source / "api_client.py")
    watcher.handler._queue_sync(str(source / "api_client.py"))
    watcher.flush()
    assert (dest / "api_client.py").read_text() == "the user's edit"


def test_a_copy_still_as_the_watcher_made_it_is_updated(tmp_path):
    source, dest = _folders(tmp_path)
    watcher = FileSyncWatcher(source, dest, debounce_ms=0)
    (source / "api_client.py").write_text("v1")
    watcher.flush()
    (source / "api_client.py").write_text("v2")
    watcher.handler._queue_sync(str(source / "api_client.py"))
    watcher.flush()
    assert (dest / "api_client.py").read_text() == "v2"


def test_a_copy_never_writes_through_a_link_out_of_the_destination(tmp_path):
    source, dest = _folders(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (source / "pkg").mkdir()
    watcher = FileSyncWatcher(source, dest, debounce_ms=0)
    (source / "api_client.py").write_text("v1")
    (source / "pkg" / "settings.json").write_text("{}")
    watcher.flush()
    # The copies become links to files that hold just what they did.
    for relative in ("api_client.py", "pkg/settings.json"):
        target = elsewhere / Path(relative).name
        shutil.copy2(dest / relative, target)
    (dest / "api_client.py").unlink()
    _symlink(dest / "api_client.py", elsewhere / "api_client.py")
    shutil.rmtree(dest / "pkg")
    _symlink(dest / "pkg", elsewhere, target_is_directory=True)

    for relative in ("api_client.py", "pkg/settings.json", "pkg/new.py"):
        (source / relative).write_text("from the agent")
        _newer(source / relative)
        watcher.handler._queue_sync(str(source / relative))
    watcher.flush()

    assert (elsewhere / "api_client.py").read_text() == "v1"
    assert (elsewhere / "settings.json").read_text() == "{}"
    assert not (elsewhere / "new.py").exists()


def test_a_source_that_is_a_link_or_is_reached_through_one_is_not_copied(tmp_path):
    source, dest = _folders(tmp_path)
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "secret.txt").write_text("not the run's")
    _symlink(source / "alias.py", tmp_path / "elsewhere" / "secret.txt")
    _symlink(source / "linked", tmp_path / "elsewhere", target_is_directory=True)
    watcher = FileSyncWatcher(source, dest, debounce_ms=0)
    watcher.handler._queue_sync(str(source / "alias.py"))
    watcher.handler._queue_sync(str(source / "linked" / "secret.txt"))
    watcher.flush()
    assert not os.path.lexists(dest / "alias.py")
    assert not os.path.lexists(dest / "linked")


def test_file_count_counts_each_copy_once(tmp_path):
    source, dest = _folders(tmp_path)
    watcher = FileSyncWatcher(source, dest, debounce_ms=0)
    for content in ("v1", "v2", "v3"):  # the same file saved again and again
        (source / "api_client.py").write_text(content)
        watcher.handler._queue_sync(str(source / "api_client.py"))
        watcher.handler.process_pending()
    (source / "README.md").write_text("found by the full pass")
    watcher.flush()
    assert watcher.handler.file_count == 2


def test_a_copy_that_fails_halfway_does_not_block_the_next(tmp_path):
    import errno

    source, dest = _folders(tmp_path)
    handler = SyncHandler(source, dest, on_error=MagicMock(), debounce_ms=0)

    def disk_full(src, dst, **kwargs):
        Path(dst).write_text("print(")
        raise OSError(errno.ENOSPC, "No space left on device")

    (source / "api_client.py").write_text("print('jobs')")
    handler._queue_sync(str(source / "api_client.py"))
    with patch("shutil.copy2", side_effect=disk_full):
        handler.process_pending()
    handler.on_error.assert_called_once()

    (source / "api_client.py").write_text("print('jobs, again')")
    handler._queue_sync(str(source / "api_client.py"))
    handler.process_pending()
    assert (dest / "api_client.py").read_text() == "print('jobs, again')"
    assert [p.name for p in dest.iterdir()] == ["api_client.py"]


def test_a_symlink_loop_in_the_destination_is_skipped(tmp_path):
    source, dest = _folders(tmp_path)
    (source / "pkg").mkdir()
    (source / "pkg" / "old.py").write_text("old")
    watcher = FileSyncWatcher(source, dest, debounce_ms=0)
    watcher.flush()
    shutil.rmtree(dest / "pkg")
    _symlink(dest / "pkg", Path("pkg"), target_is_directory=True)  # pkg -> pkg

    (source / "pkg" / "old.py").unlink()
    (source / "pkg" / "new.py").write_text("new")
    watcher.flush()
    watcher._drop_deleted()
    assert (dest / "pkg").is_symlink()


def test_sync_directory_once_skips_symlinks_symlinked_dirs_and_loops(tmp_path):
    source, dest = _folders(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "secret.txt").write_text("not the run's")
    (source / "pkg").mkdir()
    (source / "pkg" / "api.py").write_text("ok = True\n")
    _symlink(source / "alias.py", elsewhere / "secret.txt")
    _symlink(source / "linked_dir", elsewhere, target_is_directory=True)
    _symlink(source / "loop", source, target_is_directory=True)

    result_dir = sync_directory_once(source, dest / "out")

    assert (result_dir / "pkg" / "api.py").read_text() == "ok = True\n"
    assert not os.path.lexists(result_dir / "alias.py")
    assert not os.path.lexists(result_dir / "linked_dir")
    assert not os.path.lexists(result_dir / "loop")

    linked_root = tmp_path / "linked_root"
    _symlink(linked_root, elsewhere, target_is_directory=True)
    root_result = sync_directory_once(linked_root, dest / "from_linked_root")
    assert list(root_result.rglob("*")) == []


def test_sync_directory_once_skips_windows_directory_junctions(tmp_path):
    import stat
    import subprocess
    import sys

    source, dest = _folders(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "secret.txt").write_text("outside")
    (source / "api.py").write_text("ok = True\n")

    # Cross-platform reparse-point check (covers Python 3.11 Windows junctions too).
    reparse_dir = source / "reparse"
    reparse_dir.mkdir()
    (reparse_dir / "secret.txt").write_text("inside")
    real_lstat = Path.lstat
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

    def fake_lstat(self: Path):
        st = real_lstat(self)
        if self == reparse_dir:
            fake = MagicMock(wraps=st)
            fake.st_mode = st.st_mode
            fake.st_file_attributes = reparse_flag
            fake.st_reparse_tag = 0xA0000003  # a junction
            return fake
        return st

    with patch.object(Path, "lstat", fake_lstat):
        result_dir = sync_directory_once(source, dest / "out_mocked")

    assert (result_dir / "api.py").read_text() == "ok = True\n"
    assert not (result_dir / "reparse").exists()

    if sys.platform == "win32":
        ext_junction = source / "ext_junc"
        loop_junction = source / "loop_junc"
        subprocess.run(["cmd", "/c", "mklink", "/J", str(ext_junction), str(elsewhere)], check=True, capture_output=True)
        subprocess.run(["cmd", "/c", "mklink", "/J", str(loop_junction), str(source)], check=True, capture_output=True)
        try:
            win_result = sync_directory_once(source, dest / "out_real_junction")
            assert (win_result / "api.py").read_text() == "ok = True\n"
            assert not (win_result / "ext_junc").exists()
            assert not (win_result / "loop_junc").exists()
        finally:
            subprocess.run(["cmd", "/c", "rmdir", str(ext_junction)], check=False, capture_output=True)
            subprocess.run(["cmd", "/c", "rmdir", str(loop_junction)], check=False, capture_output=True)


def test_sync_directory_once_skips_temporary_and_ignored_paths(tmp_path):
    source, dest = _folders(tmp_path)
    (source / "api_client.py").write_text("client\n")
    (source / "notes.tmp").write_text("tmp\n")
    (source / "notes.tmp.bak").write_text("tmp2\n")
    (source / ".notes.swp").write_text("swp\n")
    (source / "~backup.py").write_text("tilde\n")
    (source / "__pycache__").mkdir()
    (source / "__pycache__" / "mod.pyc").write_bytes(b"pyc")
    (source / "node_modules").mkdir()
    (source / "node_modules" / "pkg.js").write_text("js\n")
    (source / "pkg").mkdir()
    (source / "pkg" / "helper.py").write_text("helper\n")

    result_dir = sync_directory_once(source, dest / "out")

    copied = sorted(p.relative_to(result_dir).as_posix() for p in result_dir.rglob("*") if p.is_file())
    assert copied == ["api_client.py", "pkg/helper.py"]


@pytest.mark.parametrize("name", [".venv", "venv"])
def test_a_python_environment_is_not_copied_and_the_copy_is_still_the_runs_own(tmp_path, name):
    from reverse_api.cli.history import _copy_key

    source, dest = _folders(tmp_path)
    (source / "api_client.py").write_text("client\n")
    venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(source / name)

    once = sync_directory_once(source, dest / "once")
    live = dest / "live"
    watcher = FileSyncWatcher(source, live)
    watcher.start()
    watcher.stop()

    for copy in (once, live):
        assert [p.name for p in copy.iterdir()] == ["api_client.py"]
        assert _copy_key(source) == _copy_key(copy) != frozenset()


def test_run_engineer_without_realtime_sync_copies_nested_files_and_skips_symlinks(tmp_path, monkeypatch):
    from reverse_api.runs import context, engineering

    monkeypatch.chdir(tmp_path)
    har = tmp_path / "recording.har"
    har.write_text('{"log": {"entries": []}}')
    out_dir = tmp_path / "run_out"
    (out_dir / "pkg").mkdir(parents=True)
    script_path = out_dir / "api_client.py"
    script_path.write_text("print('ok')\n")
    (out_dir / "pkg" / "helpers.py").write_text("VALUE = 1\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "secret.txt").write_text("outside")
    _symlink(out_dir / "alias.py", elsewhere / "secret.txt")
    _symlink(out_dir / "linked_dir", elsewhere, target_is_directory=True)

    context.config_manager.set("real_time_sync", False)
    fake_result = {"script_path": str(script_path), "usage": {}}
    with (
        patch("reverse_api.engines.runner.run_reverse_engineering", return_value=fake_result),
        patch.object(engineering, "generate_folder_name", return_value="nested_demo"),
    ):
        result = engineering.run_engineer(run_id="run1", har_path=har, prompt="nested demo", output_dir=str(tmp_path))

    assert result is not None
    copied_dir = tmp_path / "scripts" / "nested_demo"
    assert (copied_dir / "api_client.py").read_text() == "print('ok')\n"
    assert (copied_dir / "pkg" / "helpers.py").read_text() == "VALUE = 1\n"
    assert not os.path.lexists(copied_dir / "alias.py")
    assert not os.path.lexists(copied_dir / "linked_dir")
