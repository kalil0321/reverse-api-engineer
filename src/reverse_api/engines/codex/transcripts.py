"""Codex conversation stores that rae can identify and clean by thread id."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from ...runs.ownership import children, is_file, is_link

# Required columns distinguish a store from an unrelated database with a thread_id.
_STORES = {
    "history_1.sqlite": {"threads": {"id", "title"}, "thread_items": {"thread_id", "item"}},
    "state_5.sqlite": {"threads": {"id", "rollout_path", "cwd", "title", "created_at", "updated_at"}},
    "logs_1.sqlite": {"logs": {"thread_id", "ts", "level", "target", "feedback_log_body"}},
}
_TABLES = {
    "threads": "id",
    "thread_items": "thread_id",
    "thread_dynamic_tools": "thread_id",
    "stage1_outputs": "thread_id",
    "logs": "thread_id",
}


def _tables(db: sqlite3.Connection, path: Path) -> list[str]:
    required = _STORES[path.name]
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not required.keys() <= tables or db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger'").fetchone():
        raise OSError(f"{path}: unrecognized Codex schema")
    optional = {
        "thread_dynamic_tools": {"thread_id", "position", "name", "input_schema"},
        "stage1_outputs": {"thread_id", "raw_memory", "rollout_summary"},
    } if path.name == "state_5.sqlite" else {}
    found = []
    for table in tables:
        columns = {row[0] for row in db.execute("SELECT name FROM pragma_table_info(?)", (table,))}
        if table in required or table in optional or "thread_id" in columns:
            expected = required.get(table) or optional.get(table)
            if not expected or not expected <= columns:
                raise OSError(f"{path}: unrecognized conversation table")
            found.append(table)
    return sorted(found, key=lambda table: table == "threads")


def databases(home: Path) -> list[Path]:
    if is_link(home):
        raise OSError(f"{home}: linked Codex home")
    paths = []
    for path in children(home):
        if path.suffix != ".sqlite":
            continue
        if path.name not in _STORES or not is_file(path):
            raise OSError(f"{path}: unknown or linked Codex database")
        for suffix in ("-wal", "-shm", "-journal"):
            side = path.with_name(path.name + suffix)
            if is_link(side) or (side.exists() and not is_file(side)):
                raise OSError(f"{side}: linked or invalid database journal")
        try:
            # Inspect without creating a journal or recovering an unrelated database.
            with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                _tables(db, path)
        except sqlite3.Error as error:
            raise OSError(f"{path}: cannot verify Codex database ({error})") from error
        paths.append(path)
    return paths


def forget(home: Path, thread: str) -> None:
    for path in databases(home):
        try:
            with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=rw", uri=True, timeout=5)) as db:
                db.execute("PRAGMA secure_delete=ON")
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    for table in _tables(db, path):
                        query = f'FROM "{table}" WHERE "{_TABLES[table]}" = ?'
                        db.execute("DELETE " + query, (thread,))
                        if db.execute("SELECT 1 " + query, (thread,)).fetchone():
                            raise OSError(f"{path}: conversation still present")
                if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                    raise OSError(f"{path}: conversation journal busy")
        except sqlite3.Error as error:
            raise OSError(f"{path}: cannot clean Codex conversation ({error})") from error
