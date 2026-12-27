"""Purge needs evidence for each file and must keep enough history for a retry."""

import json
import os
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from reverse_api.runs import context
from reverse_api.runs.ownership import outputs
from reverse_api.runs.records import session_recorder
from tests.fake_secrets import fake_secret
from tests.test_purge_command import A, age, claude, purge, record, write  # noqa: F401
from tests.test_purge_neighbours import BATCH
from tests.test_purge_ownership import at_the_prompt, chrome  # noqa: F401


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))


def test_a_manual_recording_does_not_own_its_neighbours(tmp_path):
    har = write(tmp_path / "har" / A / "recording.har")
    context.session_manager.add_run(A, "", paths={"har_dir": str(har.parent)})
    mine = [
        write(tmp_path / "messages" / f"{A}.jsonl"),
        write(tmp_path / "checks" / A / "0123456789abcdef.json"),
        write(tmp_path / f"tmp-{A}-01234567" / "report.json"),
        write(har.with_name("metadata.json"), json.dumps({"run_id": A, "har_file": "elsewhere"})),
        write(har.with_name("a" * 40 + ".json")),
    ]
    age(tmp_path)
    said = purge(A, "--clients", "--yes", "--json")
    assert not har.exists() and all(path.exists() for path in mine)
    assert all(str(path) in said["kept"] or str(path.parent) in said["kept"] for path in mine)
    assert context.session_manager.get_run(A)


def test_a_batch_row_cannot_claim_another_job(record, tmp_path):  # noqa: F811
    record(A, tmp_path)
    folder = tmp_path / "batch" / BATCH
    log = write(folder / "0000.log")
    rows = [{"index": 0, "run_id": A, "log_path": str(log)}, {"index": 1, "log_path": "x"}]
    write(folder / "results.jsonl", "".join(json.dumps(row) + "\n" for row in rows))
    mine = [write(folder / name) for name in ("0001.log", "0001.json")]
    age(tmp_path)
    said = purge("--all", "--yes", "--json")
    assert not log.exists() and all(path.exists() for path in mine)
    assert str(folder) in said["kept"]


@pytest.mark.parametrize("replace", ["directory", "parent", "file", "edit"])
def test_the_client_must_still_be_the_one_shown(record, replace):  # noqa: F811
    har, _, _, client = record(A)
    script = client / "api_client.py"

    def swap():
        if replace != "edit":
            path = {"directory": client, "parent": client.parent, "file": script}[replace]
            path.rename(path.with_name("moved"))
        write(script, "something else")
        age(client)

    with at_the_prompt(swap):
        assert "changed" in purge(A, "--clients", code=1)
    assert har.exists() and script.read_text() == "something else" and context.session_manager.get_run(A)


def database(path, session, other=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        if other:
            db.execute("CREATE TABLE annotations (thread_id TEXT, note TEXT)")
            db.execute("INSERT INTO annotations VALUES (?, 'mine')", (session,))
        else:
            db.execute("CREATE TABLE threads (id TEXT, title TEXT)")
            db.execute("CREATE TABLE thread_items (thread_id TEXT, item TEXT)")
            db.execute("INSERT INTO threads VALUES (?, 'title')", (session,))
            db.execute("INSERT INTO thread_items VALUES (?, 'item')", (session,))
        db.commit()
    return path


@pytest.mark.parametrize("name", ["mine.sqlite", "history_1.sqlite", "link"])
def test_unverified_databases_are_untouched_and_reported(record, app_dir, tmp_path, name):  # noqa: F811
    session = str(uuid.uuid4())
    record(A, session=session, sdk="codex")
    home = app_dir / "codex"
    rollout = write(home / "sessions" / f"rollout-2026-01-02T03-04-05-{session}.jsonl")
    age(rollout)
    if name == "link":
        if os.name == "nt":
            pytest.skip("links need a right on Windows")
        path = home / "history_1.sqlite"
        path.symlink_to(database(tmp_path / "mine", session))
    else:
        path = database(home / name, session, other=True)
    before = path.read_bytes()
    said = purge(A, "--clients", "--yes", "--json", code=1)
    assert path.read_bytes() == before and any(str(path) in error for error in said["not_removed"])
    assert context.session_manager.get_run(A)["sdk_session"]["id"] == session


@pytest.mark.parametrize("archived", [True, False])
def test_codex_database_cleanup_needs_no_live_rollout(record, app_dir, archived):  # noqa: F811
    session = str(uuid.uuid4())
    record(A, session=session, sdk="codex")
    home = app_dir / "codex"
    db = database(home / "history_1.sqlite", session)
    rollout = home / "archived_sessions" / f"rollout-2026-01-02T03-04-05-{session}.jsonl"
    if archived:
        age(write(rollout))
    purge(A, "--yes")
    assert not rollout.exists() and session.encode() not in db.read_bytes()
    assert "id" not in context.session_manager.get_run(A)["sdk_session"]


def test_session_remembers_the_claude_store(record, claude, monkeypatch):  # noqa: F811
    transcript = record(A)[2]
    session_recorder(A, "agent", "claude", None, None)(transcript.stem)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    purge(A, "--yes")
    assert not transcript.exists()


@pytest.mark.parametrize("kind", ["har", "messages", "chrome"])
def test_unreadable_parent_is_a_failure(record, app_dir, kind):  # noqa: F811
    files = record(A)
    denied = app_dir / "chrome" if kind == "chrome" else app_dir / "runs" / kind
    if kind == "chrome":
        write(denied / "Default" / "Cookies")
    real = Path.iterdir

    def entries(path):
        if path == denied:
            raise PermissionError(13, "denied", str(path))
        return real(path)

    with patch.object(Path, "iterdir", entries):
        options = ["--sign-ins"] if kind == "chrome" else ["--all", "--clients"]
        said = purge(*options, "--yes", "--json", code=1)
    assert any(str(denied) in error for error in said["not_removed"])
    assert context.session_manager.get_run(A) and files[0].exists()


def test_a_recent_legacy_vault_is_reported(app_dir):
    vault = write(app_dir / "vaults" / uuid.uuid4().hex / "values.jsonl", fake_secret()).parent
    said = purge("--all", "--yes", "--json")
    assert vault.exists() and str(vault) in said["kept"]


def test_a_recent_batch_cannot_lose_its_history(record, tmp_path):  # noqa: F811
    record(A, tmp_path)
    folder = tmp_path / "batch" / BATCH
    log = write(folder / "0000.log")
    write(folder / "results.jsonl", json.dumps({"run_id": A, "index": 0, "log_path": str(log)}))
    age(tmp_path, 10 / 1440)
    said = purge("--all", "--clients", "--yes", "--json")
    if folder.exists():
        assert context.session_manager.get_run(A) and str(folder) in said["kept"]
        age(tmp_path)
        purge("--all", "--clients", "--yes")
    assert not folder.exists() and not context.session_manager.get_run(A)


def test_sign_ins_changed_while_confirming_are_reported(chrome):  # noqa: F811
    new = chrome / "Profile 2" / "Cookies"
    with at_the_prompt(lambda: write(new)):
        output = purge("--sign-ins", code=1)
    assert new.exists() and "Profile 2" in output


def test_a_stopped_capture_records_only_its_outputs(tmp_path, monkeypatch):
    from reverse_api.browser.manual import ManualBrowser
    from reverse_api.runs import capture

    def stop(browser, **kwargs):
        browser._ended_by_stop = True
        return write(browser.har_path)

    monkeypatch.setattr(capture, "generate_run_id", lambda: A)
    monkeypatch.setattr(capture, "_require_browser", lambda _: None)
    monkeypatch.setattr(ManualBrowser, "start", stop)
    capture.run_manual_capture(prompt="read", output_dir=str(tmp_path))
    har = tmp_path / "har" / A / "recording.har"
    assert list(context.session_manager.get_run(A)["artifacts"]) == [str(har)]
    mine = write(tmp_path / "messages" / f"{A}.jsonl", json.dumps({"type": "prompt", "content": "read", "timestamp": "2026-01-02"}))
    age(tmp_path)
    assert str(mine) in purge(A, "--yes", "--json")["kept"]
    assert mine.exists() and not har.exists()


def test_an_engine_and_check_record_each_output_and_preserve_replacements(tmp_path, monkeypatch):
    from reverse_api.checks.health import shape_of
    from reverse_api.cli.check import Memory
    from reverse_api.engines.runner import run_engine
    from tests.privacy.test_engines import RUN, build

    def generate(engine):
        engine.message_store.save_prompt("read")
        write(engine.scripts_dir / "client.py")
        write(engine.scripts_dir / "lib" / "module.py")

    engine = build("claude", tmp_path, generate, mode="agent")
    before = write(engine.scripts_dir / "earlier.txt")
    context.session_manager.add_run(RUN, "read", paths={"har_dir": str(engine.har_path.parent)}, artifacts={})
    run_engine(engine)
    monkeypatch.setitem(context.config_manager.config, "output_dir", str(tmp_path))
    memory = Memory(RUN, "client.py", ())
    memory.keep(shape_of([]), "2026-01-02T03:04:05")
    client = engine.scripts_dir / "client.py"
    module = engine.scripts_dir / "lib" / "module.py"
    message = engine.message_store.messages_path
    manifest = context.session_manager.get_run(RUN)["artifacts"]
    assert set(manifest) == set(map(str, [client, module, message, memory.path]))
    client.rename(client.with_suffix(".saved"))
    write(client)
    write(message, "personal")
    age(tmp_path)
    said = purge(RUN, "--clients", "--yes", "--json")
    assert not memory.path.exists() and not module.exists() and not module.parent.exists()
    assert before.exists() and client.exists() and message.exists()
    assert {str(client.parent), str(message)} <= set(said["kept"]) and context.session_manager.get_run(RUN)


def test_a_vault_is_live_only_while_its_owner_holds_it(record, app_dir):  # noqa: F811
    from reverse_api.privacy.vault import Vault

    har = record(A)[0]
    vault = Vault.create(run_id=A, base=app_dir / "runs")
    vault.hide(fake_secret(), "value")
    age(vault.path.parent)
    said = purge("--all", "--clients", "--yes", "--json")
    assert vault.path.exists() and har.exists() and A in said["still_running"] and str(vault.path.parent) in said["kept"]
    vault.owner.close()
    write(vault.path, fake_secret())
    purge(A, "--clients", "--yes")
    assert not vault.path.exists() and not context.session_manager.get_run(A)


def test_a_batch_lock_outlives_the_last_result(record, tmp_path):  # noqa: F811
    from reverse_api.runs.leftovers import created, writer

    har = record(A, tmp_path)[0]
    folder = tmp_path / "batch" / BATCH
    folder.mkdir(parents=True)
    with writer(folder) as lock:
        log = write(folder / "0000.log")
        results = write(folder / "results.jsonl", json.dumps({"index": 0, "run_id": A, "log_path": str(log)}))
        created(lock, results, log)
        age(tmp_path)
        said = purge("--all", "--clients", "--yes", "--json")
        assert A in said["still_running"] and har.exists() and log.exists() and str(folder) in said["kept"]
    write(log)
    purge("--all", "--clients", "--yes")
    assert not folder.exists() and not context.session_manager.get_run(A)


def test_a_batch_failure_keeps_the_results_and_history_for_retry(record, tmp_path):  # noqa: F811
    record(A, tmp_path)
    folder = tmp_path / "batch" / BATCH
    log = write(folder / "0000.log")
    results = write(folder / "results.jsonl", json.dumps({"index": 0, "run_id": A, "log_path": str(log)}))
    age(tmp_path)
    real = Path.unlink

    def busy(path, **kwargs):
        if path == log:
            raise PermissionError("busy")
        return real(path, **kwargs)

    with patch.object(Path, "unlink", busy):
        said = purge("--all", "--clients", "--yes", "--json", code=1)
    assert results.exists() and context.session_manager.get_run(A) and str(log) in said["not_removed"][0]
    purge("--all", "--clients", "--yes")
    assert not folder.exists() and not context.session_manager.get_run(A)


def test_a_new_conversation_copy_during_confirmation_keeps_the_id(record, app_dir):  # noqa: F811
    sid = str(uuid.uuid4())
    record(A, session=sid, sdk="codex")
    rollout = app_dir / "codex" / "archived_sessions" / f"rollout-2026-01-02T03-04-05-{sid}.jsonl"
    with at_the_prompt(lambda: write(rollout)):
        purge(A, "--clients", code=1)
    assert rollout.exists() and context.session_manager.get_run(A)["sdk_session"]["id"] == sid


def test_an_unknown_codex_table_cannot_reach_another_table_through_a_trigger(record, app_dir):  # noqa: F811
    sid = str(uuid.uuid4())
    record(A, session=sid, sdk="codex")
    path = database(app_dir / "codex" / "history_1.sqlite", sid)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE notes (text TEXT)")
        db.execute("CREATE TRIGGER cleanup AFTER DELETE ON threads BEGIN DELETE FROM notes; END")
        db.commit()
    before = path.read_bytes()
    purge(A, "--yes", code=1)
    assert path.read_bytes() == before and context.session_manager.get_run(A)["sdk_session"]["id"] == sid


def test_sign_ins_must_be_gone_before_reporting_success(chrome):  # noqa: F811
    from reverse_api.cli import purge as command

    real = command.remove

    def race(paths):
        result = real(paths)
        write(chrome / "Profile 3" / "Cookies")
        return result

    with patch.object(command, "remove", race):
        said = purge("--sign-ins", "--yes", "--json", code=1)
    assert not said["sign_ins"] and "Profile 3" in str(said["not_removed"])


def test_a_replaced_database_is_not_the_one_confirmed(record, app_dir):  # noqa: F811
    sid = str(uuid.uuid4())
    record(A, session=sid, sdk="codex")
    db = database(app_dir / "codex" / "history_1.sqlite", sid)

    def swap():
        db.rename(db.with_suffix(".saved"))
        database(db, sid)

    with at_the_prompt(swap):
        assert "changed" in purge(A, "--clients", code=1)
    assert sid.encode() in db.read_bytes() and context.session_manager.get_run(A)["sdk_session"]["id"] == sid


def test_a_codex_store_and_an_earlier_claude_store_survive_configuration_changes(record, tmp_path, monkeypatch):  # noqa: F811
    first = record(A)[2]
    session_recorder(A, "agent", "claude", None, None)(first.stem)
    sid, home = str(uuid.uuid4()), tmp_path / "codex-store"
    db = database(home / "history_1.sqlite", sid)
    session_recorder(A, "agent", "codex", None, None, options={"codex_home": str(home)})(sid)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    purge(A, "--yes")
    assert not first.exists() and sid.encode() not in db.read_bytes()


def test_an_active_batch_is_known_before_the_first_result(tmp_path, monkeypatch):
    from reverse_api.engines.runner import RunOutcome
    from reverse_api.runs import capture
    from reverse_api.runs.leftovers import writer

    results = write(tmp_path / "batch" / BATCH / "results.jsonl", "")
    monkeypatch.setenv("RAE_BATCH_DIR", str(results.parent))
    monkeypatch.setattr(capture, "generate_run_id", lambda: A)
    monkeypatch.setattr("reverse_api.engines.runner.run_engine", lambda engine: RunOutcome(None))
    monkeypatch.setitem(context.config_manager.config, "sdk", "claude")
    with writer(results.parent, results):
        capture.run_auto_capture("read", output_dir=str(tmp_path), agent_provider="auto", headless=True, interactive=False)
        har = write(tmp_path / "har" / A / "recording.har")
        context.session_manager.update_run(A, artifacts=outputs(A, tmp_path, [har.parent]))
        assert context.session_manager.get_run(A)["paths"]["batch_dir"] == str(results.parent)
        client = tmp_path / "scripts" / A
        assert client.is_dir() and context.session_manager.get_run(A)["paths"]["client_dir"] == str(client)
        age(tmp_path)
        said = purge("--all", "--clients", "--yes", "--json")
        assert A in said["still_running"] and results.exists() and har.exists() and context.session_manager.get_run(A)
    purge("--all", "--clients", "--yes")
    assert not results.exists() and not context.session_manager.get_run(A)
    assert not client.exists()


def test_a_legacy_batch_log_does_not_prove_the_json_is_ours(record, tmp_path):  # noqa: F811
    record(A, tmp_path)
    folder = tmp_path / "batch" / BATCH
    log = write(folder / "0000.log")
    mine = write(folder / "0000.json", json.dumps({"run_id": "other", "status": "ok"}))
    write(folder / "results.jsonl", json.dumps({"run_id": A, "index": 0, "log_path": str(log)}))
    age(tmp_path)
    said = purge("--all", "--yes", "--json")
    assert mine.exists() and not log.exists() and str(folder) in said["kept"]


def test_an_unavailable_legacy_conversation_does_not_lose_its_lookup(record, monkeypatch):  # noqa: F811
    transcript = record(A)[2]
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    said = purge(A, "--clients", "--yes", "--json")
    assert transcript.exists() and context.session_manager.get_run(A)["sdk_session"]["id"] == transcript.stem
    assert transcript.stem in str(said["kept"])


@pytest.mark.skipif(os.name == "nt", reason="links need a right on Windows")
def test_a_linked_chrome_profile_is_never_opened(app_dir, tmp_path):
    mine = write(tmp_path / "personal" / "Cookies")
    (app_dir / "chrome").symlink_to(mine.parent, target_is_directory=True)
    said = purge("--sign-ins", "--yes", "--json", code=1)
    assert said["not_removed"] and list(mine.parent.iterdir()) == [mine]


@pytest.mark.parametrize("field", ["run_id", "kind", "base"])
def test_the_manifest_must_agree_with_the_run_and_location(tmp_path, field):
    folder = tmp_path / "har" / A
    har = write(folder / "recording.har")
    manifest = outputs(A, tmp_path, [folder])
    manifest[str(har)][field] = "elsewhere"
    context.session_manager.add_run(A, "", paths={"har_dir": str(folder)}, artifacts=manifest)
    age(tmp_path)
    said = purge(A, "--clients", "--yes", "--json")
    assert har.exists() and str(folder) in said["kept"] and context.session_manager.get_run(A)


def test_a_legacy_client_does_not_own_its_neighbours(tmp_path):
    from reverse_api.checks.health import shape_of

    script = write(tmp_path / "scripts" / A / "api_client.py")
    context.session_manager.add_run(A, "my task", paths={"script_path": str(script)})
    msg = {"timestamp": "2026-01-02T03:04:05", "type": "prompt", "content": "my task"}
    messages = write(tmp_path / "messages" / f"{A}.jsonl", json.dumps(msg))
    check = write(tmp_path / "checks" / A / "0123456789abcdef.json", json.dumps({"shape": shape_of([]), "at": msg["timestamp"]}))
    mine = write(script.parent / "notes.md")
    age(tmp_path)
    said = purge(A, "--clients", "--yes", "--json")
    assert not any(path.exists() for path in (script, messages, check))
    assert mine.exists() and str(mine.parent) in said["kept"] and context.session_manager.get_run(A)


@pytest.mark.skipif(os.name == "nt", reason="links need a right on Windows")
def test_a_linked_recordings_parent_keeps_the_history(record, app_dir, tmp_path):  # noqa: F811
    har = record(A)[0]
    har.parent.rename(tmp_path / "moved")
    har.parent.symlink_to(tmp_path / "moved", target_is_directory=True)
    said = purge(A, "--clients", "--yes", "--json")
    assert har.exists() and str(har.parent) in said["kept"] and context.session_manager.get_run(A)


def test_a_database_with_unrecognized_conversation_tables_stays(record, app_dir):  # noqa: F811
    sid = str(uuid.uuid4())
    record(A, session=sid, sdk="codex")
    path = database(app_dir / "codex" / "history_1.sqlite", sid)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE notes (thread_id TEXT)")
        db.execute("INSERT INTO notes VALUES (?)", (sid,))
        db.commit()
    before = path.read_bytes()
    purge(A, "--clients", "--yes", code=1)
    assert path.read_bytes() == before and context.session_manager.get_run(A)


def test_state_and_log_rows_are_removed_only_for_the_last_owner(record, app_dir):  # noqa: F811
    from tests.test_purge_command import B

    sid = str(uuid.uuid4())
    for run_id in (A, B):
        record(run_id, session=sid, sdk="codex")
    home = app_dir / "codex"
    home.mkdir()
    state, logs = home / "state_5.sqlite", home / "logs_1.sqlite"
    with closing(sqlite3.connect(state)) as db:
        db.execute("CREATE TABLE threads (id TEXT, rollout_path TEXT, cwd TEXT, title TEXT, created_at INTEGER, updated_at INTEGER)")
        db.execute("INSERT INTO threads(id) VALUES (?)", (sid,))
        db.commit()
    with closing(sqlite3.connect(logs)) as db:
        db.execute("CREATE TABLE logs (thread_id TEXT, ts INTEGER, level TEXT, target TEXT, feedback_log_body TEXT)")
        db.execute("INSERT INTO logs(thread_id) VALUES (?)", (sid,))
        db.commit()
    purge(A, "--yes")
    assert all(sid.encode() in path.read_bytes() for path in (state, logs))
    purge(B, "--yes")
    assert all(sid.encode() not in path.read_bytes() for path in (state, logs))
