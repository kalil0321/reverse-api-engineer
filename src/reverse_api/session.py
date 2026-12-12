"""Session and history management for reverse-api."""

import json
import sys
import tempfile
from pathlib import Path
from typing import Any


def run_sdk(run: dict[str, Any]) -> str | None:
    """The SDK a run ran on; some agent runs in history keep it only in their SDK session."""
    return run.get("sdk") or (run.get("sdk_session") or {}).get("sdk")


class SessionManager:
    """Handles history tracking and persistence of runs."""

    def __init__(self, history_path: Path) -> None:
        self.history_path = history_path
        self.history: list[dict[str, Any]] = []
        self.load()

    def load(self) -> None:
        """Load history from disk."""
        if self.history_path.exists():
            try:
                with open(self.history_path, encoding="utf-8-sig") as f:
                    self.history = self._valid_entries(json.load(f))
            except (json.JSONDecodeError, UnicodeError, OSError):
                # Fallback to empty history if file is corrupted
                self.history = []

    def _valid_entries(self, data: Any) -> list[dict[str, Any]]:
        """The entries that have a usable run_id; the others are reported and left out."""
        entries = data if isinstance(data, list) else [data]
        valid = []
        for entry in entries:
            run_id = entry.get("run_id") if isinstance(entry, dict) else None
            if isinstance(run_id, int) and not isinstance(run_id, bool):
                entry["run_id"] = run_id = str(run_id)
            if isinstance(run_id, str) and run_id:
                valid.append(entry)
        if dropped := len(entries) - len(valid):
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
        # Avoid duplicates if updating existing run
        self.history = [r for r in self.history if r["run_id"] != run_id]
        self.history.insert(0, run_data)  # Most recent first
        self.save()

    def update_run(self, run_id: str, **kwargs: Any) -> None:
        """Update an existing run with more data (e.g., usage after engineer)."""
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
