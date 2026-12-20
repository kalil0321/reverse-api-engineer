"""Session and history management for reverse-api."""

import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any


def run_sdk(run: dict[str, Any]) -> str | None:
    """The SDK a run ran on; some agent runs in history keep it only in their SDK session."""
    return run.get("sdk") or (run.get("sdk_session") or {}).get("sdk")


def run_output_dir(run: dict[str, Any] | None) -> str | None:
    """The folder a run saved its files under, when it is not the default: its session's, else its HAR folder's base."""
    run = run or {}
    saved = (run.get("sdk_session") or {}).get("output_dir")
    if saved:
        return str(saved)
    har_dir = (run.get("paths") or {}).get("har_dir")  # <base>/har/<run_id>
    return str(Path(har_dir).parent.parent) if har_dir else None


class SessionManager:
    """Handles history tracking and persistence of runs."""

    def __init__(self, history_path: Path) -> None:
        self.history_path = history_path
        self.history: list[dict[str, Any]] = []
        self._changed: set[str] = set()  # runs this process added or updated: its copy of them is the current one
        self._unreadable = False  # the file on disk could not be read, so saving must not replace it
        self.load()

    def load(self) -> None:
        """Load history from disk."""
        self._unreadable = False
        if self.history_path.exists():
            try:
                self.history = self._read()
            except (ValueError, OSError) as e:
                # Fallback to empty history if file is corrupted; save() sets the file aside first
                self.history = []
                self._unreadable = True
                print(f"warning: could not read {self.history_path} ({e}); starting with an empty history", file=sys.stderr)

    def _read(self) -> list[dict[str, Any]]:
        """The entries on disk. Raises ValueError (bad JSON or encoding, not a list) or OSError."""
        with open(self.history_path, encoding="utf-8-sig") as f:
            data = json.load(f)
        if not isinstance(data, list):
            raise ValueError(f"expected a JSON list, not {type(data).__name__}")
        return self._valid_entries(data)

    def _merge_saved(self) -> None:
        """Takes in what other rae processes saved since this one read the file, so saving does not undo it.

        Runs this process changed keep its version. Two saves in the very same moment can still race.
        """
        if self._unreadable or not self.history_path.exists():
            return
        try:
            saved = self._read()
        except (ValueError, OSError):
            self._unreadable = True
            return
        ours = {run["run_id"]: run for run in self.history if run["run_id"] in self._changed}
        on_disk = {run["run_id"] for run in saved}
        self.history = [run for run in self.history if run["run_id"] not in on_disk] + [ours.get(run["run_id"], run) for run in saved]

    def _set_aside_unreadable(self) -> None:
        """Moves a history that could not be read out of the way, so its runs can still be recovered by hand."""
        if not self._unreadable:
            return
        if self.history_path.exists():
            backup = self.history_path.with_name(f"{self.history_path.name}.corrupt-{datetime.now():%Y%m%d-%H%M%S-%f}")
            self.history_path.replace(backup)
            print(f"warning: kept the unreadable history as {backup}", file=sys.stderr)
        self._unreadable = False

    def _valid_entries(self, data: list[Any]) -> list[dict[str, Any]]:
        """The entries that have a usable run_id; the others are reported and left out."""
        valid = []
        for entry in data:
            run_id = entry.get("run_id") if isinstance(entry, dict) else None
            if isinstance(run_id, int) and not isinstance(run_id, bool):
                entry["run_id"] = run_id = str(run_id)
            if isinstance(run_id, str) and run_id:
                valid.append(entry)
        if dropped := len(data) - len(valid):
            print(f"warning: ignored {dropped} malformed history entries in {self.history_path}", file=sys.stderr)
        return valid

    def save(self) -> None:
        """Save history to disk."""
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
                json.dump(self.history, f, indent=4)
            self._set_aside_unreadable()
            temp_path.replace(self.history_path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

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
            "output_mode": kwargs.get("output_mode", "client"),  # Track output format (client/docs)
            "usage": kwargs.get("usage", {}),
            "paths": kwargs.get("paths", {}),
        }
        self._merge_saved()
        self._changed.add(run_id)
        # Avoid duplicates if updating existing run
        self.history = [r for r in self.history if r["run_id"] != run_id]
        self.history.insert(0, run_data)  # Most recent first
        self.save()

    def update_run(self, run_id: str, **kwargs: Any) -> None:
        """Update an existing run with more data (e.g., usage after engineer)."""
        self._merge_saved()
        self._changed.add(run_id)
        for run in self.history:
            if run["run_id"] == run_id:
                if "usage" in kwargs:
                    run["usage"].update(kwargs["usage"])
                if "paths" in kwargs:
                    run["paths"].update(kwargs["paths"])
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
