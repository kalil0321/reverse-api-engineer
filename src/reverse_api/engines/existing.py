"""The client an earlier run of the same capture wrote, which the next one builds on."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from ..output.payload import client_error
from ..paths import get_history_path
from ..runs.session import SessionManager

if TYPE_CHECKING:
    from ..checks.report import RunNotes
    from .base import BaseEngineer


class ExistingClient:
    """Finds the client already there, and what to tell the agent about it."""

    def __init__(self, engineer: BaseEngineer) -> None:
        self.engineer = engineer
        self._before: tuple[int, int, int] | None = None

    def _version(self) -> tuple[int, int, int] | None:
        path = self.engineer.scripts_dir / self.engineer._get_client_filename()
        try:
            info = path.stat()
        except FileNotFoundError:
            return None
        return info.st_mtime_ns, info.st_size, info.st_ino

    def remember(self) -> None:
        if self.engineer.is_fresh:
            self._before = self._version()

    def rewrite_error(self, notes: RunNotes | None = None) -> str | None:
        """A fresh run must write its own client, even when its target already exists."""
        if self._before is None or self._version() != self._before:
            return None
        path = self.engineer.scripts_dir / self.engineer._get_client_filename()
        return client_error(f"the agent finished without rewriting {path}", (notes or self.engineer.run_notes()).report)

    def candidates(self) -> dict[str, Path]:
        """Return existing API client files keyed by language."""
        candidates: dict[str, Path] = {}
        for language, extension in self.engineer._OUTPUT_LANGUAGE_EXTENSIONS.items():
            client_path = self.engineer.scripts_dir / f"api_client{extension}"
            if client_path.exists():
                candidates[language] = client_path
        return candidates

    def recorded_path(self, existing_clients: dict[str, Path] | None = None) -> Path | None:
        """Return the last generated client path recorded in session history."""
        if self.engineer.is_fresh:
            return None

        try:
            session_manager = SessionManager(get_history_path())
            run_data = session_manager.get_run(self.engineer.run_id)
        except Exception:
            return None

        if not run_data:
            return None

        script_path = run_data.get("paths", {}).get("script_path")
        if not script_path:
            return None

        resolved_path = Path(script_path)
        if not resolved_path.exists():
            return None

        candidates = existing_clients or self.candidates()
        if resolved_path not in candidates.values():
            return None

        return resolved_path

    def preferred(self) -> tuple[str, Path] | None:
        """Return the existing client that iterative edits should continue from."""
        if self.engineer.is_fresh:
            return None

        existing_clients = self.candidates()
        if not existing_clients:
            return None

        recorded_client_path = self.recorded_path(existing_clients)
        if recorded_client_path:
            for language, client_path in existing_clients.items():
                if client_path == recorded_client_path:
                    return language, client_path

        return max(
            existing_clients.items(),
            key=lambda item: item[1].stat().st_mtime_ns,
        )

    def output_language(self, requested_language: str) -> str:
        """Keep iterative edits in the same language as the existing client."""
        if self.engineer.is_fresh:
            return requested_language

        preferred_client = self.preferred()
        if preferred_client:
            return preferred_client[0]

        return requested_language

    def path(self) -> Path | None:
        """Return the current client path when iterating on an existing run."""
        preferred_client = self.preferred()
        return preferred_client[1] if preferred_client else None

    def guidance(self) -> str:
        """Return prompt guidance for iterative edits on an existing client."""
        if self.engineer.is_fresh or not self.engineer.existing_client_path:
            return ""

        language_name = self.engineer._get_language_name()
        return (
            f"\nThere is already an existing {language_name} client for this run:\n"
            f"<existing_client>\n{self.engineer.existing_client_path}\n</existing_client>\n\n"
            f"**IMPORTANT: This is an iterative edit. Update that file in place and "
            f"keep the implementation in {language_name} unless the user explicitly asks "
            f"for a fresh rewrite.**\n"
        )
