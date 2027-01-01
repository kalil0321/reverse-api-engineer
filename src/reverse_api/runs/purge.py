"""The run folders and conversations selected for removal."""

from __future__ import annotations

import errno
import os
import re
import shutil
import stat
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..engines.codex.transcripts import databases
from ..system.files import names_another
from . import context
from .conversations import Listing, conversation, key, sessions
from .files import (
    BATCH_RE,
    GENERATED,
    absolute,
    app_dir,
    available,
    checked,
    children,
    is_link,
    located,
    open_lock,
    real,
    run_lock,
)
from .leftovers import leftovers
from .session import EARLIER_SESSIONS, run_sdk

_LATER = re.compile(r"(.+)-[0-9]{10}-[0-9a-f]{6}")
_WORK = re.compile(r"tmp-(.+)-[0-9a-f]{8}")
_CLIENT = {"scripts", "checks", "docs"}
Identity = list[tuple[int, int]]
Runs = dict[str, dict[str, Any]]


def identity(path: Path) -> Identity:
    parents: Identity = []
    checked(path, parents)
    return parents


def measure(path: Path) -> tuple[int, float]:
    info = path.lstat()
    if names_another(info):
        return 0, 0.0
    if not stat.S_ISDIR(info.st_mode):
        return info.st_size, info.st_mtime
    size, changed = 0, info.st_mtime
    for child in path.iterdir():
        count, when = measure(child)
        size, changed = size + count, max(changed, when)
    return size, changed


def _legacy_busy(paths: set[Path]) -> bool:
    changed = {p: measure(p)[1] for p in paths if p.parent.name != "vaults"}
    quiet = time.time() - max(changed.values(), default=0)
    if not -120 < quiet < 86400:
        return False
    if quiet < 120 or any(_WORK.fullmatch(p.name) for p in paths):
        return True
    said = max((at for p, at in changed.items() if p.parent.name == "messages"), default=0)
    return quiet < 3600 and any(p.parent.name == "har" and at > said and not children(p) for p, at in changed.items())


def _locations(run: dict[str, Any]) -> dict[str, Path]:
    found = {}
    for name, value in run.get("paths", {}).items():
        if not Path(value).is_absolute():
            continue
        path = located(str(Path(value).parent) if name == "script_path" else value)
        if name == "batch_dir" and path.parent.name == "batch" and BATCH_RE.fullmatch(path.name):
            found[name] = path.parent.parent
        if path.name == run["run_id"] and (name, path.parent.name) in {
            ("har_dir", "har"), ("client_dir", "scripts"), ("script_path", "scripts"), ("script_path", "docs"),
        }:
            found["docs" if path.parent.name == "docs" else name] = path.parent.parent
    return found


def _base(session: dict[str, Any]) -> Path | None:
    folder = session.get("output_dir")
    return absolute(folder) if isinstance(folder, str) and Path(folder).is_absolute() else None


@dataclass
class Trace:
    files: set[Path] = field(default_factory=set)
    clients: set[Path] = field(default_factory=set)
    roots: set[Path] = field(default_factory=set)
    copies: set[str] = field(default_factory=set)
    threads: set[str] = field(default_factory=set)
    shared: set[str] = field(default_factory=set)
    after: dict[str, Any] | None = None

    def retain(self, run: dict[str, Any], only: Path | None, clients: bool, removed: list[dict[str, Any]]) -> None:
        paths = dict(run.get("paths", {}))
        elsewhere = False
        for name, root in _locations(run).items():
            if only and only != root:
                elsewhere = True
            elif name in ("har_dir", "batch_dir") or clients:
                paths.pop("script_path" if name == "docs" else name)
        has_client = any(p.parent.name in ("scripts", "docs") for p in self.clients)
        if not elsewhere and (clients or not has_client) and len(removed) == len(sessions(run)):
            return
        self.after = {**run, "paths": paths}
        if (last := run.get("sdk_session")) in removed:
            self.after["sdk_session"] = {k: v for k, v in last.items() if k != "id"}
        if isinstance(earlier := run.get(EARLIER_SESSIONS), list):
            self.after[EARLIER_SESSIONS] = [s for s in earlier if s not in removed]
        if has_client and not clients and not paths.get("script_path"):
            paths["client_dir"] = str(next(p for p in sorted(self.clients) if p.parent.name == "scripts"))


@dataclass
class Plan:
    runs: dict[str, Trace] = field(default_factory=dict)
    others: dict[Path, set[str]] = field(default_factory=dict)
    kept: set[Path] = field(default_factory=set)
    missing: set[Path] = field(default_factory=set)
    away: set[str] = field(default_factory=set)
    going: set[str] = field(default_factory=set)
    known: set[str] = field(default_factory=set)
    saved: dict[Path, Identity] = field(default_factory=dict)
    sizes: dict[Path, int] = field(default_factory=dict)
    databases: dict[Path, Identity] = field(default_factory=dict)

    def remember(self) -> None:
        paths = set(self.others).union(*(t.files for t in self.runs.values()))
        self.saved = {path: identity(path) for path in paths}
        self.sizes = {path: measure(path)[0] for path in paths}
        if any(t.threads for t in self.runs.values()):
            self.databases = {p: identity(p) for p in databases()}


def _outputs(base: Path, locations: dict[str, dict[str, Path]], ids: tuple[str, ...], plan: Plan) -> None:
    own = base == app_dir() / "runs"
    for kind in ("har", "messages", "scripts", "docs", "checks", "work"):
        folder = base if kind == "work" else base / kind
        if kind == "docs" and own and not any(paths.get("docs") == base for paths in locations.values()):
            continue
        for path in children(folder):
            rid = path.name
            if kind == "messages":
                if path.suffix != ".jsonl":
                    continue
                rid = path.stem
            elif kind == "har" and rid not in locations and (turn := _LATER.fullmatch(rid)):
                rid = turn[1]
            elif kind == "work":
                if not (work := _WORK.fullmatch(rid)):
                    continue
                rid = work[1]
            if ids and rid not in ids:
                continue
            saved = locations.get(rid, {})
            if own and not GENERATED.fullmatch(rid):
                continue
            if not own and not any(v == base for k, v in saved.items() if k != "batch_dir"):
                if GENERATED.fullmatch(rid) or rid in locations:
                    plan.kept.add(path)
                continue
            if not own and kind == "har" and saved.get("har_dir") != base:
                continue
            if kind == "docs" and saved.get("docs") != base:
                continue
            mode = checked(path).st_mode
            if not (stat.S_ISREG(mode) if kind == "messages" else stat.S_ISDIR(mode)):
                continue
            trace = plan.runs.setdefault(rid, Trace())
            trace.roots.add(base)
            (trace.clients if kind in _CLIENT else trace.files).add(path)


def _select(plan: Plan, runs: Runs, only: Path | None, clients: bool, cutoff: float | None) -> None:
    owners: dict[tuple[str, str], set[str]] = defaultdict(set)
    for rid, run in runs.items():
        for session in sessions(run):
            owners[key(run, session)].add(rid)
    forgotten: dict[tuple[str, str], set[str]] = defaultdict(set)
    listing = Listing()
    for rid, trace in list(plan.runs.items()):
        if rid in plan.away:
            del plan.runs[rid]
            continue
        run = runs.get(rid, {})
        free = available(run_lock(rid))
        if free is False or rid in plan.going:
            plan.going.add(rid)
            del plan.runs[rid]
            continue
        removed = [s for s in sessions(run) if not only or _base(s) in (None, only)]
        for session in removed:
            sdk, sid = key(run, session)
            others = owners[sdk, sid] - {rid}
            if not others <= forgotten[sdk, sid]:
                continue
            trace.shared.update(others)
            trace.files.update(conversation(sdk, sid, session.get("store"), trace.copies, trace.threads, listing))
        if (engine := run_sdk(run)) and engine in ("opencode", "copilot", "cursor", "hermes", "agy"):
            trace.copies.add(engine)
        if free is None and _legacy_busy(trace.files):
            plan.going.add(rid)
            del plan.runs[rid]
            continue
        if cutoff is not None:
            latest = max((measure(p)[1] for p in trace.files | trace.clients), default=0.0)
            if not latest:
                try:
                    latest = datetime.fromisoformat(str(run.get("timestamp"))).timestamp()
                except (ValueError, OSError, OverflowError):
                    pass
            if latest >= cutoff:
                del plan.runs[rid]
                continue
        if clients:
            trace.files.update(trace.clients)
        if run:
            trace.retain(run, only, clients, removed)
        if not trace.files and not trace.threads and (not run or trace.after == run):
            del plan.runs[rid]
            continue
        for session in removed:
            forgotten[key(run, session)].add(rid)


def _set_aside(plan: Plan, used: dict[str, set[Path]], roots: set[Path], named: bool) -> None:
    """Leaves whole the runs of a folder that is gone: it may be on a disk that is not plugged in."""
    for root in sorted(roots):
        try:
            checked(root)
        except (FileNotFoundError, NotADirectoryError):
            if named:
                raise
            plan.missing.add(root)
    plan.away = {rid for rid, bases in used.items() if bases & plan.missing}


def discover(runs: Runs, ids: tuple[str, ...], only: Path | None, clients: bool, cutoff: float | None) -> Plan:
    plan = Plan()
    home = app_dir() / "runs"
    locations = {rid: _locations(run) for rid, run in runs.items() if re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", rid)}
    roots, used = {only or home}, {}
    for rid, paths in locations.items():
        if ids and rid not in ids:
            continue
        bases = set(paths.values()) | {base for s in sessions(runs[rid]) if (base := _base(s))}
        if only and only not in (bases or {home}):
            continue
        plan.runs[rid], used[rid] = Trace(), bases
        if not only:
            roots.update(bases)
    _set_aside(plan, used, roots - {home}, bool(only or ids))
    roots -= plan.missing
    if not only and not ids and (configured := context.config_manager.get("output_dir")):
        roots.add(real(configured))
    for root in roots:
        _outputs(root, locations, ids, plan)
    for path in children(app_dir() / "sandbox"):
        if (only or ids) and path.name not in plan.runs:
            continue
        if GENERATED.fullmatch(path.name) and stat.S_ISDIR(checked(path).st_mode):
            plan.runs.setdefault(path.name, Trace()).files.add(path)
    plan.known = set(plan.runs)
    # A manual capture has no history entry until the browser closes.
    for lock in children(app_dir() / "locks"):
        rid = lock.stem
        if lock.suffix != ".lock" or rid in plan.known or (ids and rid not in ids):
            continue
        if GENERATED.fullmatch(rid) and available(lock) is False:
            plan.known.add(rid)
            plan.going.add(rid)
    for path, owners, free in leftovers(roots, runs, locations, ids, bool(only), clients, plan.kept):
        vault = path.parent.name == "vaults"
        if only and vault and owners and not owners.intersection(plan.known):
            continue
        if vault:
            plan.known.update(owners)
        if free is False:
            plan.going.update(owners)
        if vault and owners and free is not False:
            plan.runs.setdefault(next(iter(owners)), Trace()).files.add(path)
            continue
        changed = measure(path)[1] if free is None or cutoff is not None else 0
        if free is False or (free is None and time.time() - changed < (86400 if vault else 3600)) or ids or (cutoff and changed >= cutoff):
            plan.kept.add(path)
            if not ids:
                for rid in owners:
                    plan.runs.pop(rid, None)
        else:
            plan.others[path] = owners
    plan.runs = dict(sorted(plan.runs.items()))
    _select(plan, runs, only, clients, cutoff)
    for path, owners in list(plan.others.items()):
        if owners & (plan.known - plan.runs.keys()):
            plan.kept.add(path)
            del plan.others[path]
    return plan


def _writable(path: str) -> None:
    if not is_link(Path(path)) and (os.path.isdir(path) or os.lstat(path).st_nlink == 1):
        os.chmod(path, stat.S_IMODE(os.lstat(path).st_mode) | (stat.S_IRWXU if os.path.isdir(path) else stat.S_IWUSR | stat.S_IRUSR))


def _rmtree(folder: Path) -> list[str]:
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
            elif not is_link(Path(path)) and os.path.isdir(path):
                shutil.rmtree(path)
        except OSError as error:
            if not (stayed and error.errno == errno.ENOTEMPTY):  # what it holds is named already
                stayed.append(f"{path}: {error.strerror or error}")

    if sys.version_info >= (3, 12):
        shutil.rmtree(folder, onexc=again)
    else:
        shutil.rmtree(folder, onerror=again)
    return stayed if os.path.lexists(folder) else []


def remove(paths: dict[Path, Identity]) -> list[str]:
    stayed = []
    for path, shown in paths.items():
        target = path
        try:
            if identity(path) != shown:
                raise OSError("changed meanwhile")
            if not stat.S_ISDIR(path.lstat().st_mode):
                path.unlink()
            elif path.parent.name == "batch":
                # Keep the result ids until every log is gone, so a failed batch removal can be retried.
                for child in sorted(children(path), key=lambda p: p.name == "results.jsonl"):
                    target = child
                    if names_another(child.lstat()) or not stat.S_ISDIR(child.lstat().st_mode):
                        child.unlink()
                    else:
                        shutil.rmtree(child)
                target = path
                path.rmdir()
            else:
                stayed.extend(_rmtree(path))
        except OSError as error:
            stayed.append(f"{target}: {error.strerror or error}")
    return stayed


def sign_ins() -> list[Path]:
    return [p for p in children(app_dir() / "chrome") if p.name != "rae.lock"]


@contextmanager
def held_chrome() -> Iterator[bool]:
    from ..system.processes import try_lock

    folder = app_dir() / "chrome"
    try:
        checked(folder)
    except FileNotFoundError:
        yield True
        return
    with open_lock(folder / "rae.lock") as handle:
        yield try_lock(handle)
