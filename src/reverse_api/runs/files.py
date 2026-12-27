"""Run folders and the locks shared by writers and purge."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Lock
from typing import BinaryIO

from ..paths import _validate_path_component, get_app_dir
from ..system.processes import try_lock

GENERATED = re.compile(r"[0-9a-f]{12}|crx-[0-9a-f]{8}")
BATCH_RE = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{6}")


def real(folder: str | Path) -> Path:
    return Path(os.path.realpath(os.path.expanduser(folder)))


def absolute(folder: str | Path) -> Path:
    """Links that lead to a folder are followed, a home on another disk is one. The folder itself may not be a link."""
    path = Path(os.path.abspath(os.path.expanduser(folder)))
    return real(path.parent) / path.name


def located(value: str) -> Path:
    """The recorded path of a run's folder, under its output folder as ``absolute`` names it."""
    path = Path(os.path.abspath(value))
    return absolute(path.parent.parent) / path.parent.name / path.name


def app_dir() -> Path:
    return real(get_app_dir())


def _is_link(st: os.stat_result) -> bool:
    """A symlink, or on Windows any reparse point, a junction included."""
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def is_link(path: Path) -> bool:
    try:
        return _is_link(path.lstat())
    except FileNotFoundError:
        return False


def checked(path: Path, identities: list[tuple[int, int]] | None = None) -> os.stat_result:
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if _is_link(info):
            raise OSError(f"{part}: linked path")
        if identities is not None:
            identities.append((info.st_dev, info.st_ino))
    return info


def children(folder: Path) -> list[Path]:
    try:
        checked(folder)
        return sorted(folder.iterdir())
    except FileNotFoundError:
        return []


def is_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and not _is_link(info) and info.st_nlink == 1


def run_lock(run_id: str) -> Path:
    _validate_path_component(run_id)
    return app_dir() / "locks" / f"{run_id}.lock"


def open_lock(path: Path) -> BinaryIO:
    path.parent.mkdir(exist_ok=True)
    if is_link(path.parent) or is_link(path) or (path.exists() and not is_file(path)):
        raise OSError(f"{path}: invalid lock")
    handle = path.open("a+b")
    handle.seek(0)
    return handle


def writer(folder: Path) -> BinaryIO:
    handle = (folder / "rae.lock").open("xb")
    if not try_lock(handle):
        handle.close()
        raise OSError(f"cannot lock {folder}")
    return handle


def available(path: Path) -> bool | None:
    """None means the writer did not use locks."""
    try:
        checked(path)
    except FileNotFoundError:
        return None
    if not is_file(path):
        raise OSError(f"{path}: invalid lock")
    with path.open("r+b") as handle:
        return try_lock(handle)


# A manual capture can call engineer.
_active: dict[Path, tuple[BinaryIO, int]] = {}
_guard = Lock()


@contextmanager
def working(run_id: str) -> Iterator[None]:
    """Tells purge that the run is under way. It never keeps a run from starting: another process may hold the same one."""
    held = None
    with _guard, suppress(OSError, ValueError):  # an id that names no run is refused by what reads it
        path = run_lock(run_id)
        held = _active.get(path)
        if held is None:
            handle = open_lock(path)
            if try_lock(handle):
                held = handle, 0
            else:
                handle.close()
        if held:
            _active[path] = held[0], held[1] + 1
    try:
        yield
    finally:
        if held:
            _done(path)


def _done(path: Path) -> None:
    with _guard:
        handle, count = _active[path]
        if count == 1:
            del _active[path]
            handle.close()
        else:
            _active[path] = handle, count - 1
