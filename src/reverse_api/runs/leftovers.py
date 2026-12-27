"""Batch folders, vaults and abandoned history files."""

from __future__ import annotations

import json
import re
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .files import BATCH_RE, GENERATED, app_dir, available, checked, children, is_file, located


def _jobs(folder: Path) -> set[str]:
    results = folder / "results.jsonl"
    if not is_file(results):
        return set()
    jobs = set()
    with results.open("rb") as lines:
        for line in lines:
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(row, dict) and isinstance(row.get("run_id"), str) and row["run_id"]:
                jobs.add(row["run_id"])
    return jobs


def _ran_in(saved: dict[str, Path], base: Path) -> bool:
    """Whether a run that names no batch wrote here. The results of a batch may have been copied to another project."""
    return "batch_dir" not in saved and base in saved.values()


def leftovers(
    roots: set[Path], runs: dict[str, dict[str, Any]], locations: dict[str, dict[str, Path]], ids: tuple[str, ...],
    only: bool, clients: bool, kept: set[Path],
) -> Iterator[tuple[Path, set[str], bool | None]]:
    named: dict[Path, set[str]] = {}
    for rid, run in runs.items():
        if (path := run.get("paths", {}).get("batch_dir")) and Path(path).is_absolute():
            named.setdefault(located(path), set()).add(rid)
    for base in sorted(roots):
        for folder in children(base / "batch"):
            if not BATCH_RE.fullmatch(folder.name) or not stat.S_ISDIR(checked(folder).st_mode):
                continue
            owners = named.get(folder, set())
            if not owners and base != app_dir() / "runs":
                owners = _jobs(folder)
                if not owners or not all(_ran_in(locations.get(rid, {}), base) for rid in owners):
                    kept.add(folder)
                    continue
            if not ids or owners.intersection(ids):
                yield folder, owners, available(folder / "rae.lock")

    for folder in children(app_dir() / "vaults"):
        match = re.fullmatch(r"(?:([a-zA-Z0-9_-]{1,64})-)?[0-9a-f]{32}", folder.name)
        if not match or (match[1] and match[1] not in runs and not GENERATED.fullmatch(match[1])):
            continue
        if not stat.S_ISDIR(checked(folder).st_mode):
            continue
        rid = match[1]
        if (ids and rid not in ids) or (only and not rid):
            continue
        yield folder, {rid} if rid else set(), available(folder / "rae.lock")

    if clients and not only and not ids:
        for path in children(app_dir()):
            if re.fullmatch(r"history\.json\.corrupt-[0-9]{8}-[0-9]{6}-[0-9]{6}|\.history\.json\.[a-z0-9_]{8}\.tmp", path.name) and is_file(path):
                yield path, set(), True
