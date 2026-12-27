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
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..paths import get_app_dir, get_base_output_dir
from .conversations import SESSION_ID, conversations, sessions_of, store_for
from .ownership import WORK_DIR_RE, Named, children, files_in, is_file, is_link, named_folders, run_of
from .session import SessionManager

_RUN_ID_RE = re.compile(r"[a-zA-Z0-9_-]{1,64}")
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
    forgets: set[tuple[str, str, str | None]] = field(default_factory=set)
    """The ids of its sessions with an engine that go with it."""
    shells: list[Path] = field(default_factory=list)
    """Folders that go once empty, when only some of their files do."""
    bases: list[Path] = field(default_factory=list)
    kept: list[Path] = field(default_factory=list)
    """What bears its name and the history does not name."""
    claimed: dict[Path, set[str]] = field(default_factory=dict)
    """The other runs of the whole history that have the same conversation, by its files."""

    threads: dict[tuple[Path, str], set[str]] = field(default_factory=dict)
    snapshots: dict[Path, Snapshot] = field(default_factory=dict)

    def plan(self, client: bool) -> None:
        self.snapshots = {path: snapshot(path) for path in [*self.recorded, *self.shells, *(self.client if client else [])]}

    def measure(self) -> None:
        self.changed = max((_measure(path)[1] for path in self._traffic()), default=self.changed)
        self.client_changed = max((_measure(path)[1] for path in self.client), default=0.0)

    def _traffic(self) -> list[Path]:
        return [*self.recorded, *(path for path in self.shells if path.parent.name not in ("checks", "scripts", "docs"))]

    def going(self) -> bool:
        quiet, lasts = time.time() - self.changed, _STILL_WRITTEN
        # A conversation that went on after the browser opened: some browsers record nothing.
        said = max((_measure(path)[1] for path in self.recorded if path.parent.name == "messages"), default=0.0)
        if any(WORK_DIR_RE.fullmatch(path.name) for path in self._traffic()):
            lasts = _NOT_PUT_AWAY
        elif any(path.parent.name == "har" and not children(path) and _measure(path)[1] > said for path in self._traffic()):
            lasts = _MAY_BE_WAITING
        return -_STILL_WRITTEN < quiet < lasts

    def went_on(self, days: float | None, client: bool, current: Trace | None) -> bool:
        """Looks at the disk once more: whether the run, or a client that is to go, changed since it was chosen."""
        if current is None or self.recorded != current.recorded or self.kept != current.kept or self.claimed != current.claimed:
            return True
        if self.shells != current.shells or (client and self.client != current.client) or self.threads != current.threads:
            return True
        if self.forgets != current.forgets or self.whole != current.whole:
            return True
        if any(snapshot(path) != saved for path, saved in self.snapshots.items()):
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
        emptied = any(not children(path) for path in self.shells if client or path.parent.name not in ("checks", "scripts", "docs"))
        return bool(self.recorded or self.threads) or emptied or (client and (bool(self.client) or (self.listed and self.whole and not self.kept)))

    def prune(self, paths: list[Path], client: bool) -> None:
        for folder in self.shells:
            if client or folder.parent.name not in ("checks", "scripts", "docs"):
                saved = self.snapshots[folder]
                nested = {p for path in paths if folder in path.parents for p in path.parents if folder in p.parents}
                for child in sorted(nested, reverse=True):
                    remove_empty(child, saved, mixed=True)
                remove_empty(folder, saved, mixed=folder in self.kept)

    def older_than(self, days: float, client: bool) -> bool:
        """A client that is to go too counts by its own last change and last check."""
        last = max(self.changed, self.client_changed) if client or not self.recorded else self.changed
        return time.time() - last > days * 86_400


Snapshot = dict[Path, tuple[int, ...]]


def snapshot(path: Path) -> Snapshot:
    """Parent identities and the entire tree the user is being asked to remove."""
    result: Snapshot = {}
    for parent in reversed(path.parents):
        info = parent.lstat()
        if is_link(parent):
            raise OSError(f"{parent}: linked parent")
        result[parent] = (info.st_dev, info.st_ino, info.st_mode)

    def visit(one: Path) -> None:
        info = one.lstat()
        result[one] = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if stat.S_ISDIR(info.st_mode) and not is_link(one):
            for child in children(one):
                visit(child)

    visit(path)
    return result


def _measure(path: Path) -> tuple[int, float]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return 0, 0.0
    if not stat.S_ISDIR(info.st_mode) or is_link(path):
        return info.st_size, info.st_mtime
    size, changed = 0, info.st_mtime
    for child in children(path):
        if is_link(child):
            continue
        count, when = _measure(child)
        size, changed = size + count, max(changed, when)
    return size, changed


def _bases_of(run: dict[str, Any]) -> set[Path]:
    """Every folder a run says it has files in: only where to look."""
    session = run.get("sdk_session")
    saved = session.get("output_dir") if isinstance(session, dict) else None
    named = {Path(saved)} if isinstance(saved, str) and Path(saved).is_absolute() else set()
    manifest = run.get("artifacts")
    if isinstance(manifest, dict):
        for artifact in manifest.values():
            if isinstance(artifact, dict) and artifact.get("run_id") == run["run_id"]:
                base = artifact.get("base")
                if isinstance(base, str) and Path(base).is_absolute() and ".." not in Path(base).parts:
                    named.add(Path(base))
    return {path.parent.parent for path in named_folders(run).values()} | {folder for _, _, folder, _ in sessions_of(run) if folder} | named


def _when(run: dict[str, Any]) -> float:
    try:
        return datetime.fromisoformat(str(run.get("timestamp"))).timestamp()
    except (ValueError, OSError, OverflowError):
        return 0.0


def _scope(runs: Iterable[dict[str, Any]], output_dir: str | None, only: bool) -> list[Path]:
    """The folders to look in: the one asked for alone, or with rae's own and those the history names."""
    asked, own = get_base_output_dir(output_dir).resolve(), get_base_output_dir(None).resolve()
    named = {base for run in runs for base in _bases_of(run)}
    return [asked] if only else [asked, *sorted({own, *(base.resolve() for base in named)} - {asked})]


def _own_folder() -> Path | None:
    """The folder where all is rae's; none when it is a link, since what it leads to may be anyone's."""
    folder = get_base_output_dir(None)
    return None if is_link(folder) else folder.resolve()


def _entries(named: Named) -> Iterator[tuple[str, str, Path]]:
    """What a folder holds under the names of runs: the run, the kind of thing and its path."""
    base, runs = named.base, named.runs
    for kind in ("har", "messages", "scripts", "docs", "checks"):
        if is_link(base / kind):
            for rid, run in runs.items():
                if base in _bases_of(run) and (kind in named.here[rid] or kind in ("messages", "checks") or "artifacts" in run):
                    yield rid, "linked", base / kind
            continue
        for path in children(base / kind):
            if kind == "messages" and path.suffix == ".jsonl":
                yield path.stem, kind, path
            elif kind != "messages" and (is_link(path) or stat.S_ISDIR(path.lstat().st_mode)):
                yield (run_of(path.name, runs) if kind == "har" else path.name), kind, path
    for path in children(base):
        if match := WORK_DIR_RE.fullmatch(path.name):
            yield match["run"], "work", path


def _add_entry(trace: Trace, named: Named, kind: str, path: Path, legacy_home: bool) -> None:
    run_id, base = trace.run_id, named.base
    target = trace.client if kind in ("scripts", "docs", "checks") else trace.recorded
    if kind == "linked":
        trace.kept.append(path)
        return
    if legacy_home:
        target.append(path)
    elif is_link(path) or kind == "messages" or not stat.S_ISDIR(path.lstat().st_mode):
        if kind == "messages" and named.owns(run_id, kind, path):
            target.append(path)
        else:
            trace.kept.append(path)
            return
    else:
        entries = list(files_in(path)) if kind in ("scripts", "docs") else children(path)
        files = [one for one in entries if named.owns(run_id, kind, one)]
        if len(files) != len(entries) or (not entries and path != named.here.get(run_id, {}).get(kind)):
            trace.kept.append(path)
        if not files and path != named.here.get(run_id, {}).get(kind):
            return
        target.extend(files)
        trace.shells.append(path)
    if base not in trace.bases:
        trace.bases.append(base)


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
        named = Named(base, runs)
        for run_id, kind, path in _entries(named):
            if not _RUN_ID_RE.fullmatch(run_id):
                continue
            legacy_home = base == own and "artifacts" not in runs.get(run_id, {})
            if not legacy_home and not named.looks_like_a_run(run_id):
                continue
            trace = of(run_id)
            _add_entry(trace, named, kind, path, legacy_home)
    stores: dict[tuple[str, Path], dict[str, list[Path]]] = {}
    claims: dict[Path, set[str]] = defaultdict(set)
    threads: dict[tuple[Path, str], set[str]] = defaultdict(set)
    said = {rid: sessions_of(run) for rid, run in runs.items()}
    for rid, sessions in said.items():
        for sid, sdk, _, saved in sessions:
            store = saved or store_for(sdk)
            if store is None or not SESSION_ID.fullmatch(sid):
                continue
            if (sdk, store) not in stores:
                stores[sdk, store] = conversations(sdk, store)
            for path in stores[sdk, store].get(sid, []):
                claims[path].add(rid)
            if sdk == "codex":
                threads[store, sid].add(rid)
    for run_id, run in runs.items():
        bases = _bases_of(run)
        here = not only or scope[0] in (bases or {home})
        if not _RUN_ID_RE.fullmatch(run_id) or not (here or run_id in found):
            continue
        trace = of(run_id)
        trace.listed, trace.changed = True, _when(run)
        trace.whole = not only or (bases or {home}) <= {scope[0]}
        for sid, sdk, folder, saved in said[run_id]:
            store = saved or store_for(sdk)
            if not only or scope[0] in ({folder} if folder else bases or {home}):
                if store is not None and not SESSION_ID.fullmatch(sid):
                    trace.whole = False
                    continue
                trace.forgets.add((sid, sdk, str(store) if store else None))
                if store is None:
                    continue
                paths = stores[sdk, store].get(sid, [])
                trace.recorded += [path for path in paths if path not in trace.recorded]
                trace.claimed |= {path: claims[path] - {run_id} for path in paths}
                if sdk == "codex":
                    trace.threads[store, sid] = threads[store, sid] - {run_id}
                if sdk == "claude" and not paths and saved is None:
                    trace.whole = False
                    if named_folders(run):
                        trace.kept.append(store / "projects" / f"{sid}.jsonl")
                    trace.forgets.discard((sid, sdk, str(store)))
    for path in children(get_app_dir() / "sandbox"):
        if not only or (path.name in found and (found[path.name].forgets or found[path.name].whole)):
            of(path.name).recorded.append(path)
    for trace in found.values():
        trace.measure()
    return found


def size_of(paths: Iterable[Path]) -> int:
    return sum(_measure(path)[0] for path in paths)


def _writable(path: str) -> None:
    if not is_link(Path(path)) and (os.path.isdir(path) or os.lstat(path).st_nlink == 1):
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


def remove_empty(folder: Path, saved: Snapshot, mixed: bool = False) -> None:
    """Only prune directories that contained planned files, deepest first."""
    for parent in folder.parents:
        info = parent.lstat()
        if (info.st_dev, info.st_ino, info.st_mode) != saved[parent][:3]:
            raise OSError(f"{parent}: changed meanwhile")
    info = folder.lstat()
    if (info.st_dev, info.st_ino, info.st_mode) != saved[folder][:3]:
        raise OSError(f"{folder}: changed meanwhile")
    try:
        folder.rmdir()
    except OSError as error:
        if not mixed or error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
            raise


def remove(paths: Iterable[Path]) -> list[str]:
    """Removes files and folders, never what a link leads to; says which ones stayed."""
    from ..engines.codex.transcripts import forget

    stayed = []
    for path in paths:
        try:
            if isinstance(paths, dict) and snapshot(path) != paths[path]:
                raise OSError("changed meanwhile")
            if not is_link(path) and path.is_dir():
                stayed += _rmtree(path)
            else:
                if not isinstance(paths, dict) and path.name.startswith("rollout-") and SESSION_ID.fullmatch(path.stem[-36:]):
                    for folder in path.parents:
                        if folder.name in ("sessions", "archived_sessions"):
                            forget(folder.parent, path.stem[-36:])
                            break
                path.unlink(missing_ok=True)
            if os.path.lexists(path) and not any(str(path) in line for line in stayed):
                stayed.append(f"{path}: still present")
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

    folder = get_app_dir() / "chrome"
    lock = folder / _LOCK
    if is_link(folder) or is_link(lock) or (lock.exists() and not is_file(lock)):
        raise OSError(f"{lock}: linked or invalid profile lock")
    try:
        handle = open(lock, "a+b")
    except FileNotFoundError:
        yield True  # there is no profile
        return
    with handle:
        handle.seek(0)
        yield try_lock(handle)
