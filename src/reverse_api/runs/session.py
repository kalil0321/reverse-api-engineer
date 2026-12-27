"""Session and history management for reverse-api."""

import contextlib
import json
import sys
import tempfile
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from ..system.files import move_over

EARLIER_SESSIONS = "earlier_sessions"
"""The field of a run with the sessions its last one took the place of: their id, SDK and folder. Older lines have none."""


def with_session(run: dict[str, Any], session: dict[str, Any]) -> dict[str, Any]:
    """What to change on a run that has a new session with an engine, so that the one it had can still be found."""
    last, earlier = run.get("sdk_session"), run.get(EARLIER_SESSIONS)
    kept = [one for one in earlier if isinstance(one, dict)] if isinstance(earlier, list) else []
    if isinstance(last, dict) and last.get("id"):
        kept.append({"id": last["id"], "sdk": last.get("sdk") or run_sdk(run) or "claude", "output_dir": last.get("output_dir")})
        if last.get("store"):
            kept[-1]["store"] = last["store"]
    kept = [
        one for one in kept
        if (one.get("id"), one.get("sdk"), one.get("store", session.get("store"))) != (session["id"], session.get("sdk"), session.get("store"))
    ]
    return {"sdk_session": session, **({EARLIER_SESSIONS: kept} if kept or EARLIER_SESSIONS in run else {})}


def run_sdk(run: dict[str, Any]) -> str | None:
    """The SDK a run ran on; some agent runs in history keep it only in their SDK session."""
    sdk = run.get("sdk")
    if not (isinstance(sdk, str) and sdk):
        session = run.get("sdk_session")
        sdk = session.get("sdk") if isinstance(session, dict) else None
    return sdk if isinstance(sdk, str) and sdk else None


def run_output_dir(run: dict[str, Any] | None) -> str | None:
    """The output folder used by a session, its recording or a remaining client."""
    run = run or {}
    session = run.get("sdk_session")
    saved = session.get("output_dir") if isinstance(session, dict) else None
    if isinstance(saved, str) and saved:
        return saved
    paths = run.get("paths")
    if isinstance(paths, dict):
        for name, kind in (("har_dir", "har"), ("client_dir", "scripts")):
            value = paths.get(name)
            if isinstance(value, str) and value:
                folder = Path(value)
                if folder.parent.name == kind and folder.name == run.get("run_id", folder.name):
                    return str(folder.parent.parent)
    return None


class SessionManager:
    """Handles history tracking and persistence of runs."""

    def __init__(self, history_path: Path) -> None:
        self.history_path = history_path
        self.history: list[dict[str, Any]] = []
        # Runs this process added, and runs it updated, since its last save.
        self._added: set[str] = set()
        self._changed: set[str] = set()
        # What the next save writes: the file's own entries, as it has them, with this process's runs in.
        self._to_write: list[Any] = []
        self.load()

    def load(self) -> None:
        """Load history from disk."""
        try:
            self.history = self._read()
        except (ValueError, RecursionError, OSError) as e:
            # save() sets a file that does not parse aside, and leaves one it cannot read as it is.
            self.history = []
            print(f"warning: could not read {self.history_path} ({e}); starting with an empty history", file=sys.stderr)

    def _read(self) -> list[dict[str, Any]]:
        """The entries on disk that the CLI can read, none without a file. Raises ValueError when it does not parse,
        OSError when it cannot be read."""
        return self._valid_entries(self._copies(self._read_raw()))

    def _read_raw(self) -> list[Any]:
        """The file's entries as they are, malformed ones included; raises as ``_read`` does."""
        try:
            with open(self.history_path, encoding="utf-8-sig") as f:
                data = json.load(f)
        except FileNotFoundError:
            return []
        if not isinstance(data, list):
            raise ValueError(f"expected a JSON list, not {type(data).__name__}")
        return data

    @staticmethod
    def _copies(entries: list[Any]) -> list[Any]:
        """Copies of the entries that reading may change (the entries and their paths), so the file's own stay as
        they are. Nothing deeper is copied: a field may nest deeper than a copy can go."""
        copies = []
        for entry in entries:
            if isinstance(entry, dict):
                entry = dict(entry)
                if isinstance(entry.get("paths"), dict):
                    entry["paths"] = dict(entry["paths"])
            copies.append(entry)
        return copies

    @staticmethod
    def _entry_id(entry: Any) -> str | None:
        """An entry's run_id as text, or None when it has no usable one."""
        run_id = entry.get("run_id") if isinstance(entry, dict) else None
        if isinstance(run_id, int) and not isinstance(run_id, bool):
            return str(run_id)
        return run_id if isinstance(run_id, str) and run_id else None

    def _merge_saved(self) -> bool:
        """Takes in what other rae processes saved since this one read the file, so saving does not undo it.

        A run this process added or updated since its last save keeps its version, even when the file no longer has
        it, and one it added comes first; any other run is as the file has it, or gone. False when the file does not
        parse; raises OSError when it cannot be read. Two saves in the very same moment can still race.
        """
        try:
            saved = self._read_raw()
        except (ValueError, RecursionError):  # nesting deeper than this Python's JSON reader goes counts as not parsing
            self._to_write = self.history
            return False
        ours = {run["run_id"]: run for run in self.history if run["run_id"] in self._added | self._changed}
        on_disk = {self._entry_id(entry) for entry in saved}
        first = [run for run_id, run in ours.items() if run_id in self._added or run_id not in on_disk]
        rest, placed = [], set()
        for entry in saved:
            run_id = self._entry_id(entry)
            if run_id in self._added:
                continue
            if run_id in ours:
                if run_id not in placed:  # later copies of a run this process saved are dropped: the CLI reads the first
                    # A field the CLI left out as unreadable stays in the file, under this process's update.
                    merged = {**entry, **ours[run_id]}
                    if isinstance(entry.get("paths"), dict) and isinstance(ours[run_id].get("paths"), dict):
                        merged["paths"] = {**entry["paths"], **ours[run_id]["paths"]}
                    rest.append(merged)
                    placed.add(run_id)
            else:
                rest.append(entry)  # other entries stay as the file has them, malformed or repeated ones included
        self._to_write = first + rest
        # This process's runs stay as it holds them, unsaved values included, until a save gets them on disk.
        self.history = [ours.get(run["run_id"], run) for run in self._valid_entries(self._copies(self._to_write), quiet=True)]
        return True

    def _encoded(self) -> tuple[str, bool]:
        """The history as the file gets it, and whether that loses some of the file. What the file held but JSON
        cannot write back (a number too large, or nesting deeper than the encoder goes) leaves only what the CLI
        reads."""
        try:
            return json.dumps(self._to_write, indent=4, allow_nan=False), False
        except (ValueError, RecursionError):
            return json.dumps(self.history, indent=4), True

    def _valid_entries(self, data: list[Any], *, quiet: bool = False) -> list[dict[str, Any]]:
        """The entries that have a usable run_id, the first of each run_id; the others are reported and left out of
        what the CLI reads, and stay in the file.

        A field holding another JSON type than the CLI reads is left out as if absent, so one malformed field
        costs only that field, not the run.
        """
        valid, seen, repeated = [], set(), 0
        for entry in data:
            run_id = self._entry_id(entry)
            if run_id is None:
                continue
            entry["run_id"] = run_id
            if run_id in seen:
                repeated += 1  # get_run and update_run go by the first
                continue
            seen.add(run_id)
            self._normalize_fields(entry)
            valid.append(entry)
        if quiet:
            return valid
        if dropped := len(data) - len(valid) - repeated:
            print(f"warning: ignored {dropped} malformed history entries in {self.history_path}", file=sys.stderr)
        if repeated:
            print(f"warning: ignored {repeated} repeated history entries in {self.history_path}, keeping the first of each run", file=sys.stderr)
        return valid

    @staticmethod
    def _normalize_fields(entry: dict[str, Any]) -> None:
        """Leaves out fields whose JSON type the CLI cannot read: usage, paths and sdk_session are objects,
        and the prompt and labels are text."""
        for key in ("usage", "paths", "sdk_session"):
            if key in entry and not isinstance(entry[key], dict):
                del entry[key]
        if isinstance(entry.get("paths"), dict):
            for key, value in list(entry["paths"].items()):
                if not isinstance(value, str):
                    del entry["paths"][key]
        for key in ("prompt", "timestamp", "model", "mode", "sdk"):
            if entry.get(key) is not None and not isinstance(entry[key], str):
                del entry[key]
        if entry.get("prompt") is None:
            entry.pop("prompt", None)

    def for_purge(self) -> dict[str, dict[str, Any]]:
        from .files import absolute, checked, is_file

        path = absolute(self.history_path)
        with contextlib.suppress(FileNotFoundError):
            checked(path)
            if not is_file(path):
                raise OSError(f"{path}: invalid history")
        try:
            entries = self._read_raw()
            json.dumps(entries, allow_nan=False)
            runs = self._valid_entries(self._copies(entries), quiet=True)
            if len(entries) != len(runs):
                raise ValueError("missing or repeated run id")
        except (ValueError, RecursionError, OSError) as error:
            raise OSError(f"{path}: cannot read history ({error})") from error
        self._to_write = entries
        return {run["run_id"]: run for run in runs}

    @contextlib.contextmanager
    def purging(self, shown: dict[str, dict[str, Any]]) -> Iterator[dict[str, dict[str, Any]]]:
        """Keep other saves out between the last check for shared sessions and the single history write."""
        from ..system.processes import held_lock
        from .files import is_file, is_link

        lock = self.history_path.with_name(f".{self.history_path.name}.lock")
        if is_link(lock) or (lock.exists() and not is_file(lock)):
            raise OSError(f"{lock}: invalid history lock")
        with held_lock(lock) as held:
            if not held or (runs := self.for_purge()) != shown:
                raise OSError(f"{self.history_path}: history busy or changed meanwhile")
            yield runs
            if runs != shown:
                original = {self._entry_id(entry): entry for entry in self._to_write}
                self._to_write = [run if run != shown[rid] else original[rid] for rid, run in runs.items()]
                try:
                    self._write([], True)
                except OSError as error:
                    raise OSError(f"{self.history_path}: cannot save history ({error})") from error
                self.history = list(runs.values())

    def save(self) -> None:
        """Save history to disk, with what other rae processes saved since this one read it."""
        from ..system.processes import held_lock  # loads asyncio, which commands that only read do without

        with contextlib.suppress(OSError):
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
        # Another process saving between the read and the replacement would lose its run. Without the lock it saves all
        # the same: some network filesystems have none.
        from ..repl.ledger import warn  # it reaches back here through the engines

        warnings: list[str] = []
        try:
            with held_lock(self.history_path.with_name(f".{self.history_path.name}.lock")):
                self._save(warnings)
        finally:
            for warning in warnings:  # said once the lock is free: the session may be waiting for it
                warn(warning, sys.stderr)

    def _save(self, warnings: list[str]) -> None:
        try:
            parses = self._merge_saved()
        except OSError as e:
            unsaved = f" · run {', '.join(sorted(self._added))} is not in it" if self._added else ""
            warnings.append(f"warning: could not read {self.history_path} ({e}); history not saved, so as not to replace it{unsaved}")
            return
        self._write(warnings, parses)

    def _write(self, warnings: list[str], parses: bool) -> None:
        self.history_path.parent.mkdir(parents=True, exist_ok=True)
        # Close the temporary file before replacement (required on Windows),
        # and keep it on the same filesystem for atomic replacement.
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.history_path.parent,
                prefix=f".{self.history_path.name}.", suffix=".tmp", delete=False,
            ) as f:
                temp_path = Path(f.name)
                text, lossy = self._encoded()
                f.write(text)
            if (not parses or lossy) and self.history_path.exists():
                # Kept so that its runs can still be recovered by hand.
                backup = self.history_path.with_name(f"{self.history_path.name}.corrupt-{datetime.now():%Y%m%d-%H%M%S-%f}")
                move_over(self.history_path, backup)
                why = "unreadable history" if not parses else "history, part of which cannot be saved back,"
                warnings.append(f"warning: kept the {why} as {backup}")
            move_over(temp_path, self.history_path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
        self._added.clear()
        self._changed.clear()

    def add_run(self, run_id: str, prompt: str, **kwargs: Any) -> None:
        """Add a new run to history."""
        run_data = {
            "run_id": run_id,
            "prompt": prompt,
            "timestamp": kwargs.get("timestamp"),
            "url": kwargs.get("url"),
            "model": kwargs.get("model"),
            "mode": kwargs.get("mode", "manual"),  # Track which mode was used
            "sdk": kwargs.get("sdk"),
            "usage": kwargs.get("usage", {}),
            "paths": kwargs.get("paths", {}),
        }
        # Avoid duplicates if updating existing run
        self.history = [r for r in self.history if r["run_id"] != run_id]
        self.history.insert(0, run_data)  # Most recent first
        self._added.add(run_id)
        self.save()

    def update_run(self, run_id: str, **kwargs: Any) -> None:
        """Update an existing run with more data (e.g., usage after engineer)."""
        with contextlib.suppress(OSError):  # save() reports it
            self._merge_saved()
        self._changed.add(run_id)
        for run in self.history:
            if run["run_id"] == run_id:
                for key in ("usage", "paths"):
                    if key in kwargs:
                        merged = dict(run[key]) if isinstance(run.get(key), dict) else {}
                        merged.update(kwargs[key] or {})
                        run[key] = merged
                for key, value in kwargs.items():
                    if key not in ("usage", "paths"):
                        run[key] = value
                break
        self.save()

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        """Get data for a specific run."""
        for run in self.history:
            if run["run_id"] == run_id:
                return run
        return None

    def get_history(self, limit: int = 10) -> list[dict[str, Any]]:
        """Get recent history."""
        return self.history[:limit]
