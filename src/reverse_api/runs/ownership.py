"""Which files outside rae's own folder are a run's: those the history names, and no other, whatever they hold."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..system.files import names_another

_MADE_BY_RAE_RE = re.compile(r"[0-9a-f]{12}|crx-[0-9a-f]{8}")
_LATER_TURN_RE = re.compile(r"(?P<run>[a-zA-Z0-9_-]{1,64})-\d{10}-[0-9a-f]{6}")
"""The recording of a reopened run, kept beside the first one."""


def is_link(path: Path) -> bool:
    try:
        return names_another(path.lstat())
    except OSError:
        return False


def children(folder: Path) -> list[Path]:
    """What a folder of rae's holds; nothing when it is a link, which leads out of rae's folders."""
    try:
        return [] if is_link(folder) else sorted(folder.iterdir())
    except OSError:
        return []


def run_of(name: str, runs: dict[str, dict[str, Any]]) -> str:
    """The run a recording's folder is of: the one of that very name, else the reopened one it is named after."""
    later = _LATER_TURN_RE.fullmatch(name)
    return later["run"] if later and name not in runs else name


def named_folders(run: dict[str, Any]) -> dict[str, Path]:
    """The folders of its own that a run's line in the history names, by kind: <base>/<kind>/<run_id>."""
    paths, found = run.get("paths"), {}
    given = paths if isinstance(paths, dict) else {}
    script = given.get("script_path")
    for path in (given.get("har_dir"), str(Path(script).parent) if isinstance(script, str) and script else None):
        if isinstance(path, str) and Path(path).is_absolute() and Path(path).name == run["run_id"]:
            kind = Path(path).parent.name
            if kind in ("har", "scripts", "docs"):
                found[kind] = Path(path).parent.parent.resolve() / kind / run["run_id"]
    return found


_WRITTEN = {
    "har": re.compile(r"recording\.har|metadata\.json|[0-9a-f]{40}\.\w+"),  # metadata.json is a common name: see below
    "checks": re.compile(r"[0-9a-f]{16}\.json(?:\.\d+\.tmp)?"),
    "work": re.compile(r"report\.json"),
}


def is_file(path: Path) -> bool:
    return path.is_file() and not is_link(path)


def written_by_rae(kind: str, folder: Path) -> list[Path]:
    """The files of a folder that bear the names rae gives there."""
    found = [path for path in children(folder) if _WRITTEN[kind].fullmatch(path.name) and is_file(path)]
    return [path for path in found if path.name != "metadata.json" or _tells_of_a_recording(path)]


def _tells_of_a_recording(path: Path) -> bool:
    try:
        held = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(held, dict) and {"run_id", "har_file"} <= held.keys()


class Named:
    """What the history places in a folder that is not rae's own: the client it names goes whole, and of
    the recording and what lies next to them under the run's id, the files that bear rae's names."""

    def __init__(self, base: Path, runs: dict[str, dict[str, Any]]) -> None:
        self.runs = runs
        self._here = {run_id: {k for k, path in named_folders(run).items() if path.parent.parent == base} for run_id, run in runs.items()}

    def whole(self, run_id: str, kind: str, path: Path) -> bool:
        here = self._here.get(run_id, set())
        if kind == "messages":
            return bool(here) and is_file(path)
        return kind in ("scripts", "docs") and kind in here

    def files(self, run_id: str, kind: str, path: Path) -> list[Path] | None:
        """The files of a folder that go one by one, and the folder with them once empty; None when it is not the run's."""
        return written_by_rae(kind, path) if self._here.get(run_id) and kind in _WRITTEN and path.is_dir() and not is_link(path) else None

    def batch(self, folder: Path) -> list[Path]:
        """The results of a batch that ran a run placed here, and the files of the jobs they list; nothing of any other."""
        results = folder / "results.jsonl"
        try:
            lines = [json.loads(line) for line in results.read_text(encoding="utf-8").splitlines()] if is_file(results) else []
        except (OSError, ValueError, RecursionError):
            return []
        jobs = [line for line in lines if isinstance(line, dict)]
        if not any(self._here.get(str(job.get("run_id"))) for job in jobs):
            return []
        started = [job["index"] for job in jobs if type(job.get("index")) is int and job.get("log_path")]
        names = {f"{index:04d}{ending}" for index in started for ending in (".json", ".log")}
        return [path for path in children(folder) if path.name in {results.name, *names} and is_file(path)]

    def looks_like_a_run(self, run_id: str) -> bool:
        """Whether the user should hear that it was kept."""
        return run_id in self.runs or _MADE_BY_RAE_RE.fullmatch(run_id) is not None
