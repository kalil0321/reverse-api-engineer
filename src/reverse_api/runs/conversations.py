"""Sessions named in history and the local copies the SDKs keep."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any

from . import context
from .files import absolute, app_dir, checked, children, is_file, real
from .session import EARLIER_SESSIONS, run_sdk

_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}|[0-9a-f]{32}")
_STAMP = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}"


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


def _rollouts(root: Path, sid: str, depth: int = 0) -> list[Path]:
    found = []
    for path in children(root):
        if depth == 3 and re.fullmatch(f"rollout-{_STAMP}-{sid}[.]jsonl", path.name):
            found.append(path)
        elif depth < 3 and re.fullmatch("[0-9]{2}" if depth else "[0-9]{4}", path.name) and stat.S_ISDIR(checked(path).st_mode):
            found.extend(_rollouts(path, sid, depth + 1))
    return found


def conversation(sdk: str, sid: str, saved: Any, copies: set[str], threads: set[str]) -> list[Path]:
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
        paths = [p / f"{sid}.jsonl" for p in children(home / "projects") if stat.S_ISDIR(checked(p).st_mode)]
        if not saved and not paths:
            raise OSError(f"{home}/projects: cannot locate Claude session {sid}")
    elif sdk == "codex":
        threads.add(sid)
        paths = _rollouts(home / "sessions", sid) + _rollouts(home / "archived_sessions", sid, 3)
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
