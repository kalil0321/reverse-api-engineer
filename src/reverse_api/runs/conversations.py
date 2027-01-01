"""Sessions named in history and the local copies the SDKs keep."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import context
from .files import absolute, app_dir, checked, children, is_file, real
from .session import EARLIER_SESSIONS, run_sdk

_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}|[0-9a-f]{32}")
_STAMP = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}"
_ROLLOUT = re.compile(f"rollout-{_STAMP}-(?P<sid>{_ID.pattern})[.]jsonl")


def store_for(sdk: str, codex_home: str | None = None) -> Path | None:
    if sdk == "claude":
        return real(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")
    if sdk == "codex":
        return absolute(codex_home) if codex_home else app_dir() / "codex"
    if sdk == "antigravity":
        return app_dir() / "antigravity_sessions"
    return None


def sessions(run: dict[str, Any]) -> list[dict[str, Any]]:
    earlier = run.get(EARLIER_SESSIONS)
    all_sessions = [run.get("sdk_session"), *(earlier if isinstance(earlier, list) else [])]
    return [s for s in all_sessions if isinstance(s, dict) and isinstance(s.get("id"), str) and s["id"]]


def key(run: dict[str, Any], session: dict[str, Any]) -> tuple[str, str]:
    sdk = session.get("sdk") or (run_sdk(run) if session is run.get("sdk_session") else None)
    return str(sdk or "claude"), session["id"]


def _rollouts(root: Path, depth: int = 0) -> Iterator[tuple[str, Path]]:
    """Codex's conversations under a folder, each with its session's id."""
    for path in children(root):
        if depth == 3 and (named := _ROLLOUT.fullmatch(path.name)):
            yield named["sid"], path
        elif depth < 3 and re.fullmatch("[0-9]{2}" if depth else "[0-9]{4}", path.name) and stat.S_ISDIR(checked(path).st_mode):
            yield from _rollouts(path, depth + 1)


def _names(folder: Path) -> set[str] | None:
    """None for a folder that cannot be listed: what it holds may still be reached by name."""
    try:
        return set(os.listdir(folder))
    except OSError:
        return None


class Listing:
    """What the SDKs' folders hold, read once for all the sessions looked for: they can have hundreds of folders."""

    def __init__(self) -> None:
        self._projects: dict[Path, dict[Path, set[str] | None]] = {}
        self._rollouts: dict[Path, dict[str, list[Path]]] = {}

    def projects(self, home: Path) -> dict[Path, set[str] | None]:
        """The names in each of Claude's project folders."""
        if home not in self._projects:
            folders = [p for p in children(home / "projects") if stat.S_ISDIR(checked(p).st_mode)]
            self._projects[home] = {p: _names(p) for p in folders}
        return self._projects[home]

    def rollouts(self, home: Path) -> dict[str, list[Path]]:
        """Codex's conversations by session."""
        if home not in self._rollouts:
            found: dict[str, list[Path]] = {}
            for sid, path in (*_rollouts(home / "sessions"), *_rollouts(home / "archived_sessions", 3)):
                found.setdefault(sid, []).append(path)
            self._rollouts[home] = found
        return self._rollouts[home]


def conversation(sdk: str, sid: str, saved: Any, copies: set[str], threads: set[str], listing: Listing) -> list[Path]:
    home = store_for(sdk, context.config_manager.get("codex_home"))
    if home is None:
        copies.add(sdk)
        return []
    if saved is not None:
        if not isinstance(saved, str) or not Path(saved).is_absolute():
            raise OSError(f"{sid}: invalid conversation store")
        home = real(saved) if sdk == "claude" else absolute(saved)
    if sdk in ("codex", "antigravity") and home != store_for(sdk):
        copies.add(f"{sdk} in {home}")
        return []
    if not _ID.fullmatch(sid):
        return []
    if saved:
        checked(home)
    if sdk == "claude":
        projects, name = listing.projects(home), f"{sid}.jsonl"
        if not saved and not projects:
            raise OSError(f"{home}/projects: cannot locate Claude session {sid}")
        paths = [project / name for project, names in projects.items() if names is None or name in names]
    elif sdk == "codex":
        threads.add(sid)
        paths = listing.rollouts(home).get(sid, [])
    else:
        checked(home)
        paths = [home / f"{sid}.pb"]
    found = []
    for path in paths:
        try:
            if stat.S_ISREG(checked(path).st_mode):
                if not is_file(path):
                    raise OSError(f"{path}: linked conversation")
                found.append(path)
        except FileNotFoundError:
            pass
    return found
