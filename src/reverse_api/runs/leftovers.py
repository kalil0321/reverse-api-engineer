"""Vaults of stopped runs, batch files and history backups."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

from ..paths import get_app_dir
from ..system.processes import try_lock
from .ownership import BATCH_RE, Named, children, is_file, is_link
from .purge import _measure, _own_folder, _scope
from .session import SessionManager


def writer(folder: Path, *paths: Path, run_id: str | None = None, base: Path | None = None) -> BinaryIO:
    handle = (folder / "rae.lock").open("xb")
    if not try_lock(handle):
        handle.close()
        raise OSError(f"cannot lock {folder}")
    # Windows locks the first byte. The owner remains readable while the lock is held.
    handle.write(b" " + json.dumps([str(folder), run_id, str(base) if base else None]).encode() + b"\n")
    created(handle, *paths)
    return handle


def created(handle: BinaryIO, *paths: Path) -> None:
    for path in paths:
        info = path.lstat()
        handle.write(json.dumps([path.name, info.st_dev, info.st_ino]).encode() + b"\n")
    handle.flush()


def _owner(lock: Path) -> tuple[bool, str | None, Path | None, dict[str, list[int]]]:
    if not is_file(lock):
        raise OSError(f"{lock}: invalid ownership record")
    with lock.open("r+b") as handle:
        live = not try_lock(handle)
        handle.seek(1)
        try:
            folder, rid, base = json.loads(handle.readline())
            if folder != str(lock.parent) or not isinstance(rid, (str, type(None))):
                raise ValueError
            files = {} if live else {name: [dev, ino] for name, dev, ino in map(json.loads, handle)}
            return live, rid, Path(base) if base else None, files
        except (TypeError, ValueError, RecursionError) as error:
            raise OSError(f"{lock}: unreadable ownership record") from error


def _jobs(folder: Path, named: Named) -> tuple[set[str], list[Path]]:
    results = folder / "results.jsonl"
    owners = {rid for rid, run in named.runs.items() if (run.get("paths") or {}).get("batch_dir") == str(folder) and named.here[rid]}
    paths: set[Path] = set()
    if not is_file(results):
        return owners, []
    valid, matched = True, False
    with results.open("rb") as lines:
        for line in lines:
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                valid = False
                continue
            if not isinstance(row, dict) or not isinstance(row.get("run_id"), str) or not named.here.get(row["run_id"]):
                valid = False
                continue
            owners.add(str(row["run_id"]))
            index = row.get("index")
            if type(index) is not int or index < 0:
                valid &= row.get("event") == "result"
                continue
            log = folder / f"{index:04d}.log"
            if row.get("log_path") != str(log):
                valid &= row.get("event") == "result"
                continue
            matched = True
            if is_file(log):
                paths.add(log)
            out = log.with_suffix(".json")
            if is_file(out):
                try:
                    payload = json.loads(out.read_bytes())
                except (ValueError, RecursionError):
                    continue
                if isinstance(payload, dict) and payload.get("run_id") == row["run_id"] and payload.get("status") in ("ok", "error"):
                    paths.add(out)
    return owners, [*sorted(paths), *([results] if matched and valid else [])]


@dataclass
class Leftovers:
    paths: list[Path] = field(default_factory=list)
    kept: list[Path] = field(default_factory=list)
    pending: set[str] = field(default_factory=set)
    live: set[str] = field(default_factory=set)
    owners: dict[Path, set[str]] = field(default_factory=dict)

    def include(self, folder: Path, owners: set[str], paths: list[Path], defer: bool) -> None:
        self.owners[folder] = owners
        if defer or not paths or (folder not in paths and set(paths) != set(children(folder))):
            self.kept.append(folder)
            self.pending.update(owners)
        if not defer:
            self.paths.extend(paths)


def leftovers(
    history: SessionManager, runs: dict[str, dict[str, Any]], output_dir: str | None, days: float | None,
    client: bool, only: bool, ids: tuple[str, ...],
) -> Leftovers:
    plan = Leftovers()
    least = (days or 0) * 86_400
    scope = _scope(runs.values(), output_dir, only)
    for base in scope:
        named = Named(base, runs)
        for folder in children(base / "batch"):
            if not BATCH_RE.fullmatch(folder.name) or is_link(folder) or not folder.is_dir():
                continue
            owners, paths = _jobs(folder, named)
            if ids and not owners.intersection(ids):
                continue
            lock = folder / "rae.lock"
            live = False
            grace = 3600.0
            if lock in children(folder):
                live, _, _, files = _owner(lock)
                grace = 0.0
                paths = []
                for path in children(folder):
                    if is_file(path) and path.name in files and re.fullmatch(r"results\.jsonl|\d{4,}\.(json|log)", path.name):
                        info = path.lstat()
                        if files[path.name] == [info.st_dev, info.st_ino]:
                            paths.append(path)
                if not owners and base != _own_folder():
                    paths.clear()
                elif set(paths) == set(children(folder)) - {lock}:
                    paths.append(lock)
            elif base == _own_folder():
                paths = [folder]
            if live:
                plan.live.update(owners)
            # A named run does not authorize removal of a shared batch.
            defer = live or bool(ids) or time.time() - _measure(folder)[1] <= max(grace, least)
            plan.include(folder, owners, paths, defer)

    for folder in children(get_app_dir() / "vaults"):
        if not re.fullmatch(r"[0-9a-f]{32}", folder.name) or is_link(folder) or not folder.is_dir():
            continue
        lock = folder / "rae.lock"
        owners = set()
        grace = 86_400.0
        live = False
        if lock in children(folder):
            live, rid, location, files = _owner(lock)
            if (only and location not in scope) or (ids and rid not in ids):
                continue
            if rid:
                owners.add(rid)
            if live:
                plan.live.update(owners)
            grace = 0.0
            values = folder / "values.jsonl"
            if not live and (not is_file(values) or files.get(values.name) != [values.lstat().st_dev, values.lstat().st_ino]):
                plan.include(folder, owners, [], True)
                continue
        elif only or ids:
            continue
        unknown = set(children(folder)) - {folder / "values.jsonl", lock}
        plan.include(folder, owners, [folder], bool(unknown) or live or time.time() - _measure(folder)[1] <= max(grace, least))
    if client and not only and not ids:
        backup = re.compile(re.escape(history.history_path.name) + r"\.corrupt-[\d-]+")
        for path in children(history.history_path.parent):
            if backup.fullmatch(path.name) and is_file(path):
                (plan.paths if time.time() - _measure(path)[1] > least else plan.kept).append(path)
    return plan
