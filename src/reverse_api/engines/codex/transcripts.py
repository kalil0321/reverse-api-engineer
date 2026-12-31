"""The rows Codex keeps of a conversation, in the databases of the home that only rae's runs use."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from ...runs.files import app_dir, children, is_file, is_link

_THREAD = frozenset({"thread_id", "parent_thread_id", "child_thread_id"})


def _named(db: sqlite3.Connection) -> list[tuple[str, str]]:
    """The tables and columns that name a thread. Each version of Codex may bring its own."""
    tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    return [
        (table.replace('"', '""'), column)
        for table in tables
        for (column,) in db.execute("SELECT name FROM pragma_table_info(?)", (table,))
        if column in _THREAD or (table, column) == ("threads", "id")
    ]


def databases() -> list[Path]:
    paths = [path for path in children(app_dir() / "codex") if path.suffix == ".sqlite"]
    for path in paths:
        for part in (path, *(path.with_name(path.name + suffix) for suffix in ("-wal", "-shm", "-journal"))):
            if is_link(part) or (part.exists() and not is_file(part)):
                raise OSError(f"{part}: linked or invalid Codex database")
    return paths


def forget(thread: str) -> None:
    for path in databases():
        try:
            with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=rw", uri=True, timeout=5)) as db:
                db.execute("PRAGMA secure_delete=ON")
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    named = _named(db)
                    for table, column in named * 2:  # a trigger may write the thread in another table again
                        db.execute(f'DELETE FROM "{table}" WHERE "{column}" = ?', (thread,))
                    if any(db.execute(f'SELECT 1 FROM "{table}" WHERE "{column}" = ?', (thread,)).fetchone() for table, column in named):
                        raise OSError(f"{path}: conversation still present")
                if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                    raise OSError(f"{path}: conversation journal busy")
        except sqlite3.Error as error:
            raise OSError(f"{path}: cannot clean Codex conversation ({error})") from error
