"""What Codex keeps of a conversation beside its rollout file: rows in its databases, the text of each step included."""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path


def forget(rollout: Path) -> None:
    """Takes the conversation of a rollout file out of the databases of its Codex home. An OSError says that some stayed."""
    thread = rollout.stem[-36:]
    home = next((folder.parent for folder in rollout.parents if folder.name in ("sessions", "archived_sessions")), None)
    for path in sorted(home.glob("*.sqlite")) if home else []:
        try:
            with contextlib.closing(sqlite3.connect(path, timeout=5, isolation_level=None)) as database:
                if _delete(database, thread):
                    # The deleted text stays in the file's free pages and in its journal until then.
                    database.execute("VACUUM")
                    database.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error as error:
            raise OSError(None, f"the conversation is still in {path.name} ({error})") from error


def _delete(database: sqlite3.Connection, thread: str) -> bool:
    """By the name of the columns: the tables change from one Codex to the next."""
    gone = 0
    for (table,) in database.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        name = table.replace('"', '""')
        columns = {row[1] for row in database.execute(f'PRAGMA table_info("{name}")')}
        column = "thread_id" if "thread_id" in columns else "id" if table == "threads" else None
        if column:
            gone += database.execute(f'DELETE FROM "{name}" WHERE {column} = ?', (thread,)).rowcount
    return gone > 0
