"""Where a run's current and earlier conversations were stored."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any

from ..paths import get_app_dir
from .ownership import children, files_in, is_file, is_link
from .session import EARLIER_SESSIONS, run_sdk

SESSION_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}|[0-9a-f]{32}")


def store_for(sdk: str, codex_home: str | None = None) -> Path | None:
    if sdk == "claude":
        return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser().absolute()
    if sdk == "codex":
        return Path(codex_home).expanduser().absolute() if codex_home else get_app_dir() / "codex"
    if sdk == "antigravity":
        return get_app_dir() / "antigravity_sessions"
    return None


def sessions_of(run: dict[str, Any]) -> list[tuple[str, str, Path | None, Path | None]]:
    last, earlier = run.get("sdk_session"), run.get(EARLIER_SESSIONS)
    found = []
    for n, session in enumerate([last, *(earlier if isinstance(earlier, list) else [])]):
        if isinstance(session, dict) and isinstance(session.get("id"), str) and session["id"]:
            sdk = str(session.get("sdk") or (None if n else run_sdk(run)) or "claude")
            folder, store = session.get("output_dir"), session.get("store")
            if store is not None and (not isinstance(store, str) or not Path(store).is_absolute() or ".." in Path(store).parts):
                raise OSError(f"{run['run_id']}: invalid conversation store")
            base = Path(folder) if isinstance(folder, str) and Path(folder).is_absolute() else None
            found.append((session["id"], sdk, base, Path(store) if store else None))
    return found


def conversations(sdk: str, home: Path) -> dict[str, list[Path]]:
    found: dict[str, list[Path]] = {}

    def add(sid: str, path: Path) -> None:
        if SESSION_ID.fullmatch(sid):
            if is_link(path):
                raise OSError(f"{path}: linked conversation")
            found.setdefault(sid, []).append(path)

    if is_link(home):
        raise OSError(f"{home}: linked conversation store")
    if sdk == "claude":
        projects = home / "projects"
        if is_link(projects):
            raise OSError(f"{projects}: linked conversation store")
        for project in children(projects):
            if is_link(project):
                raise OSError(f"{project}: linked conversation project")
            if stat.S_ISDIR(project.lstat().st_mode):
                for path in children(project):
                    if path.suffix == ".jsonl" and is_file(path):
                        add(path.stem, path)
                    elif stat.S_ISDIR(path.lstat().st_mode):
                        add(path.name, path)
                    elif SESSION_ID.fullmatch(path.stem):
                        raise OSError(f"{path}: invalid conversation file")
    elif sdk == "codex":
        for tree in ("sessions", "archived_sessions"):
            root = home / tree
            if is_link(root):
                raise OSError(f"{root}: linked conversation store")
            for path in files_in(root):
                if is_link(path):
                    raise OSError(f"{path}: linked conversation path")
                if path.name.startswith("rollout-") and path.suffix == ".jsonl":
                    if not is_file(path):
                        raise OSError(f"{path}: invalid rollout file")
                    add(path.stem[-36:] if SESSION_ID.fullmatch(path.stem[-36:]) else path.stem[-32:], path)
    elif sdk == "antigravity":
        for path in children(home):
            add(path.stem, path)
    return found
