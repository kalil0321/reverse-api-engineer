"""What Codex keeps of a run beside its rollout file goes with it."""

import contextlib
import sqlite3
import uuid

from reverse_api.runs import context
from reverse_api.runs.records import session_recorder
from tests.fake_secrets import fake_secret
from tests.test_purge_command import A, age, purge


def test_purge_takes_the_conversation_out_of_the_databases_of_codex(app_dir):
    tmp_path = app_dir / "codex"
    tmp_path.mkdir()
    mine, other, secret = str(uuid.uuid4()), str(uuid.uuid4()), fake_secret("a7Q")
    with contextlib.closing(sqlite3.connect(tmp_path / "history_1.sqlite")) as database:
        database.execute("PRAGMA journal_mode=WAL")
        database.execute("CREATE TABLE thread_items (thread_id TEXT, item TEXT)")
        database.execute("CREATE TABLE threads (id TEXT, title TEXT)")
        for thread, text in ((mine, secret), (other, "kept")):
            database.execute("INSERT INTO thread_items VALUES (?, ?)", (thread, text))
            database.execute("INSERT INTO threads VALUES (?, ?)", (thread, text))
        database.commit()
    rollout = tmp_path / "sessions" / "2026" / "01" / "02" / f"rollout-2026-01-02T03-04-05-{mine}.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text(secret)
    age(rollout)
    context.session_manager.add_run(A, "jobs", sdk="codex")
    session_recorder(A, "engineer", "codex", None, None)(mine)
    assert purge(A, "--yes", "--json")["runs"] == [A] and not rollout.exists()
    left = b"".join(path.read_bytes() for path in tmp_path.glob("*.sqlite*"))
    assert secret.encode() not in left and mine.encode() not in left and other.encode() in left

    (tmp_path / "history_1.sqlite").write_bytes(b"not a database, whatever its name says")
    rollout.write_text("again")
    context.session_manager.add_run(A, "jobs", sdk="codex")
    session_recorder(A, "engineer", "codex", None, None)(mine)
    assert "history_1.sqlite" in purge(A, "--yes", "--json", code=1)["not_removed"][0] and rollout.exists()
