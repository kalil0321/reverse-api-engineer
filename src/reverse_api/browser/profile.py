"""Playwright's saved browser profile, which one browser at a time can open: the first run takes it, and a run that
starts meanwhile gets a profile of its own."""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path
from typing import IO, Any

from ..system.processes import try_lock


def _lock_path() -> Path:
    # The profile is Playwright's own, shared by every RAE_HOME of the user, so its lock is too.
    user = os.getuid() if hasattr(os, "getuid") else "user"
    return Path(tempfile.gettempdir()) / f"rae-playwright-profile-{user}.lock"


class SavedProfile:
    """A run's claim on the saved profile; the OS drops it when the process ends."""

    def __init__(self) -> None:
        self._handle: IO[Any] | None = None

    def claim(self) -> bool:
        """Whether this run holds the profile. A lock file that cannot be opened counts as taken."""
        if self._handle is not None:
            return True
        try:
            fd = os.open(_lock_path(), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0), 0o600)
        except OSError:
            return False
        handle = os.fdopen(fd, "r+")
        if not try_lock(handle):
            handle.close()
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            with contextlib.suppress(OSError):
                handle.close()
