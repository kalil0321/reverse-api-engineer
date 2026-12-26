"""What rae recorded of a run, and its removal: the traffic, the conversation, and when asked the client."""

from __future__ import annotations

import errno
import os
import re
import shutil
import stat
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..paths import get_app_dir, get_base_output_dir
from .ownership import Named, children, is_link, named_folders, run_of
from .session import EARLIER_SESSIONS, SessionManager, run_sdk

_RUN_ID_RE = re.compile(r"[a-zA-Z0-9_-]{1,64}")
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_WORK_DIR_RE = re.compile(r"tmp-(?P<run>[a-zA-Z0-9_-]{1,64})-[0-9a-f]{8}")
_BATCH_RE = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")
_STILL_WRITTEN, _MAY_BE_WAITING, _NOT_PUT_AWAY = 120.0, 3600.0, 86_400.0
"""Seconds since its last change during which a run may still be going: any run, one that has recorded nothing yet, and one
whose work or vault was not put away, which may wait for its user."""


@dataclass
class Trace:
    """The files of one run."""

    run_id: str
    recorded: list[Path] = field(default_factory=list)
    client: list[Path] = field(default_factory=list)
    changed: float = 0.0
    client_changed: float = 0.0
    listed: bool = False
    """Whether the history has a line of it."""
    whole: bool = True
    """Whether nothing of it is outside the folder the purge is limited to."""
    forgets: set[str] = field(default_factory=set)
    """The ids of its sessions with an engine that go with it."""
    shells: list[Path] = field(default_factory=list)
    """Folders that go once empty, when only some of their files do."""
    bases: list[Path] = field(default_factory=list)
    kept: list[Path] = field(default_factory=list)
    """What bears its name and the history does not name."""
    claimed: dict[Path, set[str]] = field(default_factory=dict)
    """The other runs of the whole history that have the same conversation, by its files."""

    def measure(self) -> None:
        self.changed = max((_measure(path)[1] for path in self._traffic()), default=self.changed)
        self.client_changed = max((_measure(path)[1] for path in self.client), default=0.0)

    def _traffic(self) -> list[Path]:
        return [*self.recorded, *(path for path in self.shells if path.parent.name != "checks")]

    def going(self) -> bool:
        quiet, lasts = time.time() - self.changed, _STILL_WRITTEN
        # A conversation that went on after the browser opened: some browsers record nothing.
        said = max((_measure(path)[1] for path in self.recorded if path.parent.name == "messages"), default=0.0)
        if any(_WORK_DIR_RE.fullmatch(path.name) for path in self._traffic()):
            lasts = _NOT_PUT_AWAY
        elif any(path.parent.name == "har" and not children(path) and _measure(path)[1] > said for path in self._traffic()):
            lasts = _MAY_BE_WAITING
        return -_STILL_WRITTEN < quiet < lasts

    def went_on(self, days: float | None, client: bool) -> bool:
        """Looks at the disk once more: whether the run, or a client that is to go, changed since it was chosen."""
        known = {*self._traffic(), *self.kept}
        for base in self.bases:
            for path in children(base):
                if (match := _WORK_DIR_RE.fullmatch(path.name)) and match["run"] == self.run_id and path not in known:
                    return True
        self.measure()
        return self.going() or (days is not None and not self.older_than(days, client))

    def paths(self, client: bool, gone: Iterable[Trace]) -> list[Path]:
        """What goes with the run, once the runs in ``gone`` have: a conversation goes with the last that has it, and a run
        that keeps its own still has it."""
        gone = list(gone)
        recorded = [
            path for path in self.recorded
            if not (others := self.claimed.get(path)) or others <= {one.run_id for one in gone if path in one.recorded}
        ]  # fmt: skip
        return [*recorded, *(self.client if client else [])]

    def removable(self, client: bool) -> bool:
        emptied = any(not children(path) for path in self.shells if path.parent.name != "checks")
        return bool(self.recorded) or emptied or (client and (bool(self.client) or (self.listed and self.whole)))

    def older_than(self, days: float, client: bool) -> bool:
        """A client that is to go too counts by its own last change and last check."""
        last = max(self.changed, self.client_changed) if client or not self.recorded else self.changed
        return time.time() - last > days * 86_400


def _measure(path: Path) -> tuple[int, float]:
    """Bytes and last change of a file or a folder, links counted as themselves."""
    try:
        first = os.lstat(path)
    except OSError:
        return 0, 0.0
    size, changed = first.st_size, first.st_mtime
    if stat.S_ISDIR(first.st_mode):
        size = 0
        for folder, _, names in os.walk(path):
            for name in names:
                try:
                    found = os.lstat(os.path.join(folder, name))
                except OSError:
                    continue
                size, changed = size + found.st_size, max(changed, found.st_mtime)
    return size, changed


class _Conversations:
    """The copies of the conversations that the engines keep, by the id of their session."""

    def __init__(self) -> None:
        self._claude: dict[str, list[Path]] | None = None
        self._codex: dict[str, list[Path]] | None = None

    def of(self, session_id: str, sdk: str) -> list[Path]:
        if not (_UUID_RE.fullmatch(session_id) or re.fullmatch(r"[0-9a-f]{32}", session_id)):  # what else a history holds could name other files
            return []
        if sdk == "claude":
            if self._claude is None:
                projects = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
                self._claude = self._by_id(path for project in children(projects.resolve()) for path in children(project))
            return self._claude.get(session_id, [])
        if sdk == "codex":
            if self._codex is None:
                self._codex = self._by_id((get_app_dir() / "codex" / "sessions").rglob("rollout-*.jsonl"))
            return self._codex.get(session_id, [])
        return [path for path in children(get_app_dir() / "antigravity_sessions") if session_id in path.name] if sdk == "antigravity" else []

    @staticmethod
    def _by_id(paths: Iterable[Path]) -> dict[str, list[Path]]:
        found: dict[str, list[Path]] = {}
        for path in paths:
            name = path.name.removesuffix(".jsonl")
            if _UUID_RE.fullmatch(name[-36:]) and (len(name) == 36 or name.startswith("rollout-")):
                found.setdefault(name[-36:], []).append(path)
        return found


def sessions_of(run: dict[str, Any]) -> list[tuple[str, str, Path | None]]:
    """The sessions a run had with its engines, the last one first: the id, the SDK and the folder it ran in."""
    last, earlier = run.get("sdk_session"), run.get(EARLIER_SESSIONS)
    found = []
    for n, session in enumerate([last, *(earlier if isinstance(earlier, list) else [])]):
        if isinstance(session, dict) and isinstance(session.get("id"), str) and session["id"]:
            sdk, folder = session.get("sdk") or (None if n else run_sdk(run)) or "claude", session.get("output_dir")
            found.append((session["id"], str(sdk), Path(folder).resolve() if isinstance(folder, str) and Path(folder).is_absolute() else None))
    return found


def _bases_of(run: dict[str, Any]) -> set[Path]:
    """Every folder a run says it has files in: only where to look."""
    session = run.get("sdk_session")
    saved = session.get("output_dir") if isinstance(session, dict) else None
    named = {Path(saved).resolve()} if isinstance(saved, str) and Path(saved).is_absolute() else set()
    return {path.parent.parent for path in named_folders(run).values()} | {folder for *_, folder in sessions_of(run) if folder} | named


def _when(run: dict[str, Any]) -> float:
    try:
        return datetime.fromisoformat(str(run.get("timestamp"))).timestamp()
    except (ValueError, OSError, OverflowError):
        return 0.0


def _scope(runs: Iterable[dict[str, Any]], output_dir: str | None, only: bool) -> list[Path]:
    """The folders to look in: the one asked for alone, or with rae's own and those the history names."""
    asked, own = get_base_output_dir(output_dir).resolve(), get_base_output_dir(None).resolve()
    named = {base for run in runs for base in _bases_of(run)}
    return [asked] if only else [asked, *sorted({own, *named} - {asked})]


def _own_folder() -> Path | None:
    """The folder where all is rae's; none when it is a link, since what it leads to may be anyone's."""
    folder = get_base_output_dir(None)
    return None if is_link(folder) else folder.resolve()


def _entries(base: Path, runs: dict[str, dict[str, Any]]) -> Iterator[tuple[str, str, Path]]:
    """What a folder holds under the names of runs: the run, the kind of thing and its path."""
    for kind in ("har", "messages", "scripts", "docs", "checks"):
        for path in children(base / kind):
            if kind == "messages" and path.suffix == ".jsonl":
                yield path.stem, kind, path
            elif kind != "messages" and path.is_dir():
                yield (run_of(path.name, runs) if kind == "har" else path.name), kind, path
    for path in children(base):
        if match := _WORK_DIR_RE.fullmatch(path.name):
            yield match["run"], "work", path


def traces(history: SessionManager, output_dir: str | None, *, only: bool = False) -> dict[str, Trace]:
    """Every run rae has files of, in its folder and in those its history names, and the runs only the history has.
    ``only`` keeps to the given folder, and to the runs that have files there or that the history places there."""
    found: dict[str, Trace] = {}
    runs = {run["run_id"]: run for run in history.history}
    scope, home = _scope(runs.values(), output_dir, only), get_base_output_dir(None).resolve()
    own = _own_folder()

    def of(run_id: str) -> Trace:
        return found.setdefault(run_id, Trace(run_id))

    for base in scope:
        named = None if base == own else Named(base, runs)
        for run_id, kind, path in _entries(base, runs):
            if not _RUN_ID_RE.fullmatch(run_id):
                continue
            whole = named is None or named.whole(run_id, kind, path)
            files = [path] if whole or named is None else named.files(run_id, kind, path)
            if files is not None:
                trace = of(run_id)
                (trace.client if kind in ("scripts", "docs", "checks") else trace.recorded).extend(files)
                if not whole:
                    trace.shells.append(path)
                    if len(files) < len(children(path)):
                        trace.kept.append(path)
                if base not in trace.bases:
                    trace.bases.append(base)
            elif named and named.looks_like_a_run(run_id):
                of(run_id).kept.append(path)
    engines, claims = _Conversations(), defaultdict[Path, set[str]](set)
    said = {run_id: [(*session, engines.of(*session[:2])) for session in sessions_of(run)] for run_id, run in runs.items()}
    for run_id, sessions in said.items():
        for *_, paths in sessions:
            for path in paths:
                claims[path].add(run_id)
    for run_id, run in runs.items():
        bases = _bases_of(run)
        here = not only or scope[0] in (bases or {home})
        if not _RUN_ID_RE.fullmatch(run_id) or not (here or run_id in found):
            continue
        trace = of(run_id)
        trace.listed, trace.changed = True, _when(run)
        trace.whole = not only or (bases or {home}) <= {scope[0]}
        for session_id, _, folder, paths in said[run_id]:
            if not only or scope[0] in ({folder} if folder else bases or {home}):
                trace.forgets.add(session_id)
                trace.recorded += [path for path in paths if path not in trace.recorded]
                trace.claimed |= {path: claims[path] - {run_id} for path in paths}
    for path in children(get_app_dir() / "sandbox"):
        if not only or (path.name in found and (found[path.name].forgets or found[path.name].whole)):
            of(path.name).recorded.append(path)
    for trace in found.values():
        trace.measure()
    return found


def batches(runs: dict[str, dict[str, Any]], output_dir: str | None, *, only: bool = False) -> tuple[dict[Path, list[Path]], list[Path]]:
    """The folders of the batches with what goes of each, and those of which something stays."""
    goes: dict[Path, list[Path]] = {}
    stays: list[Path] = []
    for base in _scope(runs.values(), output_dir, only):
        named = None if base == _own_folder() else Named(base, runs)
        for folder in children(base / "batch"):
            if _BATCH_RE.fullmatch(folder.name):
                goes[folder] = [folder] if named is None else named.batch(folder)
                if named and len(goes[folder]) < len(children(folder)):
                    stays.append(folder)
    return goes, stays


def of_no_run(
    history: SessionManager, runs: dict[str, dict[str, Any]], output_dir: str | None, days: float | None, client: bool, *, only: bool = False
) -> list[Path]:
    """What belongs to no single run: the logs of the batches, the credentials a killed run left, and with the clients
    the damaged histories set aside, which hold the prompts. ``runs`` are those of the history before any was removed."""
    least = (days or 0) * 86_400
    goes = batches(runs, output_dir, only=only)[0]
    aged = [(path, _MAY_BE_WAITING) for path in goes]
    if not only:
        aged += [(path, _NOT_PUT_AWAY) for path in children(get_app_dir() / "vaults") if re.fullmatch(r"[0-9a-f]{32}", path.name)]
    if client and not only:
        backup = re.compile(re.escape(history.history_path.name) + r"\.corrupt-[\d-]+")
        aged += [(path, 0.0) for path in children(history.history_path.parent) if backup.fullmatch(path.name)]
    return [one for path, lives in aged if time.time() - _measure(path)[1] > max(lives, least) for one in goes.get(path, [path])]


def size_of(paths: Iterable[Path]) -> int:
    return sum(_measure(path)[0] for path in paths)


def _writable(path: str) -> None:
    if not os.path.islink(path):
        os.chmod(path, stat.S_IMODE(os.lstat(path).st_mode) | (stat.S_IRWXU if os.path.isdir(path) else stat.S_IWUSR | stat.S_IRUSR))


def _rmtree(folder: Path) -> list[str]:
    """Removes a folder; a file or a folder in it that is only read-only goes too. Says what stayed."""
    stayed: list[str] = []

    def again(call: Callable[..., Any], path: str, _: Any) -> None:
        if not os.path.lexists(path):
            return
        try:
            if Path(path) != folder:
                _writable(os.path.dirname(path))
            _writable(path)
            if call in (os.unlink, os.remove, os.rmdir):
                call(path)
            elif os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path)
        except OSError as error:
            if not (stayed and error.errno == errno.ENOTEMPTY):  # what it holds is named already
                stayed.append(f"{path}: {error.strerror or error}")

    if sys.version_info >= (3, 12):
        shutil.rmtree(folder, onexc=again)
    else:
        shutil.rmtree(folder, onerror=again)
    return stayed if os.path.lexists(folder) else []


def remove_empty(folders: Iterable[Path]) -> None:
    for folder in folders:
        with suppress(OSError):  # something is still in it
            folder.rmdir()


def remove(paths: Iterable[Path]) -> list[str]:
    """Removes files and folders, never what a link leads to; says which ones stayed."""
    from ..engines.codex.transcripts import forget

    stayed = []
    for path in paths:
        try:
            if path.is_dir() and not is_link(path):
                stayed += _rmtree(path)
            else:
                if path.name.startswith("rollout-"):  # first, since the file's name is what leads to the rest
                    forget(path)
                path.unlink(missing_ok=True)
        except OSError as error:
            stayed.append(f"{path}: {error.strerror or error}")
    return stayed


_LOCK = "rae.lock"


def sign_ins() -> list[Path]:
    """The whole profile of rae's own Chrome, where the user signed in to sites in manual mode. Its lock file stays: a
    capture that starts meanwhile must find it held."""
    return [path for path in children(get_app_dir() / "chrome") if path.name != _LOCK]


@contextmanager
def held_chrome() -> Iterator[bool]:
    """Keeps captures out of the profile of rae's own Chrome meanwhile; yields False when one has it open."""
    from ..system.processes import try_lock

    try:
        handle = open(get_app_dir() / "chrome" / _LOCK, "a+b")
    except FileNotFoundError:
        yield True  # there is no profile
        return
    except OSError:
        yield False
        return
    with handle:
        yield try_lock(handle)
