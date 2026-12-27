"""Evidence that an output belongs to a particular run."""

from __future__ import annotations

import hashlib
import json
import re
import stat
from collections.abc import Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from .sync import _is_link

_MADE_BY_RAE_RE = re.compile(r"[0-9a-f]{12}|crx-[0-9a-f]{8}")
_LATER_TURN_RE = re.compile(r"(?P<run>[a-zA-Z0-9_-]{1,64})-\d{10}-[0-9a-f]{6}")
WORK_DIR_RE = re.compile(r"tmp-(?P<run>[a-zA-Z0-9_-]{1,64})-[0-9a-f]{8}")
BATCH_RE = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")


def is_link(path: Path) -> bool:
    try:
        return _is_link(path.lstat())
    except FileNotFoundError:
        return False


def children(folder: Path) -> list[Path]:
    try:
        return [] if is_link(folder) else sorted(folder.iterdir())
    except FileNotFoundError:
        return []
    except OSError as error:
        raise OSError(f"{folder}: {error.strerror or error}") from error


def is_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and not _is_link(info) and info.st_nlink == 1


def files_in(folder: Path) -> Iterator[Path]:
    for path in children(folder):
        if not is_link(path) and stat.S_ISDIR(path.lstat().st_mode):
            yield from files_in(path)
        else:
            yield path


def run_of(name: str, runs: dict[str, dict[str, Any]]) -> str:
    later = _LATER_TURN_RE.fullmatch(name)
    return later["run"] if later and name not in runs else name


def named_folders(run: dict[str, Any]) -> dict[str, Path]:
    paths = run.get("paths") or {}
    found = {}
    for key, kinds in (("har_dir", ("har",)), ("client_dir", ("scripts",)), ("script_path", ("scripts", "docs"))):
        value = paths.get(key)
        if not isinstance(value, str) or not Path(value).is_absolute() or ".." in Path(value).parts:
            continue
        folder = Path(value).parent if key == "script_path" else Path(value)
        if folder.name == run["run_id"] and folder.parent.name in kinds:
            found[folder.parent.name] = folder.parent.parent.resolve() / folder.parent.name / folder.name
    return found


def _artifact(run_id: str, kind: str, base: Path, path: Path) -> dict[str, Any]:
    info = path.lstat()
    with path.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    return {"run_id": run_id, "kind": kind, "base": str(base), "device": info.st_dev, "inode": info.st_ino, "sha256": digest}


def outputs(run_id: str, base: Path, folders: Iterable[Path]) -> dict[str, Any]:
    """Take a manifest at the writer, without following links or claiming neighbouring files."""
    result: dict[str, Any] = {}
    for folder in folders:
        if is_link(folder.parent) or is_link(folder):
            continue
        kind = "work" if folder.parent == base else folder.parent.name
        if folder.parent.parent == base / "checks":
            kind = "checks"
        if kind in ("messages", "checks"):
            paths: Iterable[Path] = [folder]
        elif kind == "work":
            paths = [folder / "report.json"]
        elif kind == "har":
            paths = [folder / name for name in _recording(folder, run_id, True)]
        else:
            paths = files_in(folder)
        for path in paths:
            if is_file(path):
                result[str(path)] = _artifact(run_id, kind, base, path)
    return result


def record_outputs(run_id: str, base: Path, folders: list[Path], before: dict[str, Any]) -> None:
    from . import context

    run = context.session_manager.get_run(run_id)
    if not run:
        return
    saved = run.get("artifacts", {})
    if not isinstance(saved, dict):
        return
    written = outputs(run_id, base, folders)
    # A pre-existing file that was never ours does not become ours by appending to it.
    added = {key: value for key, value in written.items() if key not in before or (key in saved and saved[key] == before[key] != value)}
    if added:
        context.session_manager.update_run(run_id, artifacts={**saved, **added}, legacy_outputs=run.get("legacy_outputs", "artifacts" not in run))


def _json(path: Path) -> dict[str, Any]:
    if not is_file(path):
        return {}
    try:
        data = json.loads(path.read_bytes())
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _messages(path: Path, run: dict[str, Any]) -> bool:
    matched = False
    try:
        with path.open("rb") as lines:
            for line in lines:
                row = json.loads(line)
                if not isinstance(row, dict) or not isinstance(row.get("type"), str) or "content" not in row:
                    return False
                datetime.fromisoformat(str(row.get("timestamp")))
                if row.get("run_id", run["run_id"]) != run["run_id"]:
                    return False
                if row.get("run_id") or (row["type"] == "prompt" and run.get("prompt") and row["content"] == run["prompt"]):
                    matched = True
    except (ValueError, RecursionError):
        return False
    return matched


def _recording(folder: Path, run_id: str, named: bool) -> set[str]:
    har = folder / "recording.har"
    metadata = _json(folder / "metadata.json")
    found: set[str] = set()
    if metadata.get("run_id") == run_id and metadata.get("har_file") == str(har):
        found.add("metadata.json")
    if named or found:
        found.add(har.name)
    if found and not any(re.fullmatch(r"[0-9a-f]{40}\.\w+", path.name) for path in children(folder)):
        return found
    log = _json(har).get("log")
    if not isinstance(log, dict):
        return found
    creator = log.get("creator")
    if not found and not (isinstance(creator, dict) and creator.get("name") in ("reverse-api-engineer", "Playwright")):
        return found
    found.add(har.name)
    entries = log.get("entries")
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict):
            for side, key in (("request", "postData"), ("response", "content")):
                message = entry.get(side)
                body = message.get(key) if isinstance(message, dict) else None
                name = body.get("_file") if isinstance(body, dict) else None
                if isinstance(name, str) and re.fullmatch(r"[0-9a-f]{40}\.\w+", name):
                    found.add(name)
    return found


class Named:
    def __init__(self, base: Path, runs: dict[str, dict[str, Any]]) -> None:
        self.base, self.runs = base, runs
        self.recordings: dict[Path, set[str]] = {}
        self.here = {rid: {k: p for k, p in named_folders(run).items() if p.parent.parent == base} for rid, run in runs.items()}

    def owns(self, run_id: str, kind: str, path: Path) -> bool:
        run = self.runs.get(run_id)
        if not run or not is_file(path):
            return False
        manifest = run.get("artifacts", {})
        if not isinstance(manifest, dict):
            return False
        if str(path) in manifest:
            return bool(manifest[str(path)] == _artifact(run_id, kind, self.base, path))
        if "artifacts" in run and not run.get("legacy_outputs"):
            return False
        here = self.here.get(run_id)
        if not here:
            return False
        if kind == "messages":
            return _messages(path, run)
        if kind == "har":
            if path.parent not in self.recordings:
                self.recordings[path.parent] = _recording(path.parent, run_id, here.get("har") == path.parent)
            return path.name in self.recordings[path.parent]
        if kind in ("scripts", "docs"):
            return here.get(kind) == path.parent and path.name == Path(run["paths"].get("script_path", "")).name
        if kind == "checks" and re.fullmatch(r"[0-9a-f]{16}\.json(?:\.\d+\.tmp)?", path.name):
            from ..checks.health import is_shape

            entry = _json(path)
            try:
                datetime.fromisoformat(str(entry.get("at")))
            except ValueError:
                return False
            return "scripts" in here and is_shape(entry.get("shape")) and entry.get("run_id", run_id) == run_id
        if kind == "work" and path.name == "report.json":
            from ..checks.report import REPORT_OUTCOMES

            report = _json(path)
            if report.get("outcome") not in REPORT_OUTCOMES or report.get("run_id", run_id) != run_id:
                return False
            return bool(report.get("run_id") or {"blocked_by", "endpoints", "items", "reason", "platform", "access"} <= report.keys())
        return False

    def looks_like_a_run(self, run_id: str) -> bool:
        return run_id in self.runs or _MADE_BY_RAE_RE.fullmatch(run_id) is not None
