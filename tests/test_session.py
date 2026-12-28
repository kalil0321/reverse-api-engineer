"""Tests for runs/session.py - SessionManager."""

import json
from contextlib import nullcontext
from pathlib import Path

import pytest

from reverse_api.runs import context
from reverse_api.runs.records import session_recorder
from reverse_api.runs.session import SessionManager, run_sdk


class TestSessionManagerInit:
    """Test SessionManager initialization."""

    def test_empty_history_when_no_file(self, history_path):
        """SessionManager starts with empty history when no file exists."""
        sm = SessionManager(history_path)
        assert sm.history == []

    def test_loads_existing_history(self, history_path):
        """SessionManager loads history from existing file."""
        history_path.parent.mkdir(parents=True, exist_ok=True)
        history_path.write_text(json.dumps([{"run_id": "abc123", "prompt": "test"}]))
        sm = SessionManager(history_path)
        assert len(sm.history) == 1
        assert sm.history[0]["run_id"] == "abc123"

    def test_corrupted_json_falls_back_to_empty(self, history_path):
        """SessionManager uses empty history when file has invalid JSON."""
        history_path.parent.mkdir(parents=True, exist_ok=True)
        history_path.write_text("not valid json")
        sm = SessionManager(history_path)
        assert sm.history == []

    def test_malformed_entries_are_left_out(self, history_path, capsys):
        """An entry that isn't an object with a run_id costs only that entry."""
        history_path.parent.mkdir(parents=True, exist_ok=True)
        entries = [None, {"prompt": "no id"}, {"run_id": ""}, {"run_id": True}, {"run_id": 42}, {"run_id": "abc123"}]
        history_path.write_text(json.dumps(entries))

        sm = SessionManager(history_path)

        assert [r["run_id"] for r in sm.history] == ["42", "abc123"]
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "ignored 4 malformed history entries" in captured.err
        assert str(history_path) in captured.err

        sm.add_run("new", "prompt")
        assert [r["run_id"] for r in sm.history] == ["new", "42", "abc123"]

    @pytest.mark.parametrize("content", ["{}", "null", '{"run_id": "abc123"}'])
    def test_history_that_is_not_a_list(self, history_path, content):
        """SessionManager doesn't treat a JSON object as a list of runs."""
        history_path.parent.mkdir(parents=True, exist_ok=True)
        history_path.write_text(content)
        assert SessionManager(history_path).history == []


class TestSessionManagerAddRun:
    """Test adding runs to history."""

    def test_add_run_basic(self, history_path):
        """Add a basic run to history."""
        sm = SessionManager(history_path)
        sm.add_run("run1", "test prompt")
        assert len(sm.history) == 1
        assert sm.history[0]["run_id"] == "run1"
        assert sm.history[0]["prompt"] == "test prompt"
        assert sm.history[0]["mode"] == "manual"

    def test_add_run_with_kwargs(self, history_path):
        """Add a run with additional metadata."""
        sm = SessionManager(history_path)
        sm.add_run(
            "run1",
            "test prompt",
            url="https://example.com",
            model="claude-sonnet-4-6",
            mode="agent",
            sdk="claude",
            usage={"input_tokens": 100},
            paths={"har": "/path/to/har"},
        )
        run = sm.history[0]
        assert run["url"] == "https://example.com"
        assert run["model"] == "claude-sonnet-4-6"
        assert run["mode"] == "agent"
        assert run["sdk"] == "claude"
        assert run["usage"]["input_tokens"] == 100
        assert run["paths"]["har"] == "/path/to/har"

    def test_add_run_most_recent_first(self, history_path):
        """Most recent run is first in history."""
        sm = SessionManager(history_path)
        sm.add_run("run1", "first")
        sm.add_run("run2", "second")
        assert sm.history[0]["run_id"] == "run2"
        assert sm.history[1]["run_id"] == "run1"

    def test_add_run_deduplicates(self, history_path):
        """Adding a run with same ID replaces the old one."""
        sm = SessionManager(history_path)
        sm.add_run("run1", "original")
        sm.add_run("run1", "updated")
        assert len(sm.history) == 1
        assert sm.history[0]["prompt"] == "updated"

    def test_add_run_persists_to_disk(self, history_path):
        """Adding a run saves to disk."""
        sm = SessionManager(history_path)
        sm.add_run("run1", "test")
        with open(history_path) as f:
            data = json.load(f)
        assert len(data) == 1
        assert data[0]["run_id"] == "run1"


class TestSessionManagerUpdateRun:
    """Test updating existing runs."""

    def test_update_usage(self, history_path):
        """Update usage data for an existing run."""
        sm = SessionManager(history_path)
        sm.add_run("run1", "test", usage={"input_tokens": 100})
        sm.update_run("run1", usage={"output_tokens": 50})
        run = sm.get_run("run1")
        assert run["usage"]["input_tokens"] == 100
        assert run["usage"]["output_tokens"] == 50

    def test_update_paths(self, history_path):
        """Update paths data for an existing run."""
        sm = SessionManager(history_path)
        sm.add_run("run1", "test", paths={"har": "/old"})
        sm.update_run("run1", paths={"scripts": "/new"})
        run = sm.get_run("run1")
        assert run["paths"]["har"] == "/old"
        assert run["paths"]["scripts"] == "/new"

    def test_update_other_fields(self, history_path):
        """Update arbitrary fields for an existing run."""
        sm = SessionManager(history_path)
        sm.add_run("run1", "test")
        sm.update_run("run1", model="claude-opus-4-6", status="complete")
        run = sm.get_run("run1")
        assert run["model"] == "claude-opus-4-6"
        assert run["status"] == "complete"

    def test_update_nonexistent_run(self, history_path):
        """Updating a nonexistent run does nothing."""
        sm = SessionManager(history_path)
        sm.add_run("run1", "test")
        sm.update_run("nonexistent", model="new")
        # Should not crash, run1 should be unchanged
        assert sm.get_run("run1")["model"] is None


class TestSessionManagerGetRun:
    """Test retrieving runs."""

    def test_get_existing_run(self, history_path):
        """Get run by ID."""
        sm = SessionManager(history_path)
        sm.add_run("run1", "test")
        run = sm.get_run("run1")
        assert run is not None
        assert run["run_id"] == "run1"

    def test_get_nonexistent_run(self, history_path):
        """Get returns None for nonexistent run."""
        sm = SessionManager(history_path)
        assert sm.get_run("nonexistent") is None


class TestSessionManagerGetHistory:
    """Test getting history list."""

    def test_get_history_default_limit(self, history_path):
        """Get history with default limit."""
        sm = SessionManager(history_path)
        for i in range(15):
            sm.add_run(f"run{i}", f"prompt {i}")
        history = sm.get_history()
        assert len(history) == 10  # Default limit

    def test_get_history_custom_limit(self, history_path):
        """Get history with custom limit."""
        sm = SessionManager(history_path)
        for i in range(5):
            sm.add_run(f"run{i}", f"prompt {i}")
        history = sm.get_history(limit=3)
        assert len(history) == 3

    def test_get_history_less_than_limit(self, history_path):
        """Get history when fewer entries than limit."""
        sm = SessionManager(history_path)
        sm.add_run("run1", "test")
        history = sm.get_history(limit=10)
        assert len(history) == 1


class TestSessionManagerSave:
    """Test save functionality."""

    def test_save_creates_parent_dirs(self, tmp_path):
        """Save creates parent directories."""
        history_path = tmp_path / "nested" / "dir" / "history.json"
        sm = SessionManager(history_path)
        sm.add_run("run1", "test")
        assert history_path.exists()


def test_interrupted_save_preserves_previous_history(tmp_path, monkeypatch):
    import pytest

    path = tmp_path / "history.json"
    manager = SessionManager(path)
    manager.add_run("original", "keep me")
    original = path.read_bytes()
    manager.history.insert(0, {"run_id": "new"})

    def interrupted_encoding(self):
        raise KeyboardInterrupt

    monkeypatch.setattr(SessionManager, "_encoded", interrupted_encoding)
    with pytest.raises(KeyboardInterrupt):
        manager.save()
    assert path.read_bytes() == original
    assert SessionManager(path).history[0]["run_id"] == "original"
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize(
    "run,sdk",
    [
        ({"sdk": "claude", "sdk_session": {"sdk": "codex"}}, "claude"),
        ({"sdk": None, "sdk_session": {"sdk": "codex"}}, "codex"),
        ({"sdk": None}, None),
        ({"sdk": 7, "sdk_session": {"sdk": "codex"}}, "codex"),
        ({"sdk": None, "sdk_session": "codex"}, None),
    ],
    ids=["its own", "from its SDK session", "unknown", "sdk not text", "session not an object"],
)
def test_a_runs_sdk(run, sdk):
    assert run_sdk(run) == sdk


@pytest.mark.parametrize("content", ['[{"run_id": "old", "prompt": "x"},', '{"run_id": "old"}'])
def test_an_unreadable_history_is_set_aside_not_overwritten(tmp_path, content, capsys):
    path = tmp_path / "history.json"
    path.write_text(content)
    sm = SessionManager(path)
    assert path.read_text() == content  # reading alone changes nothing
    sm.add_run("new", "y")
    sm.add_run("newer", "z")
    assert [r["run_id"] for r in json.loads(path.read_text())] == ["newer", "new"]
    (backup,) = tmp_path.glob("history.json.corrupt-*")
    assert backup.read_text() == content
    assert "could not read" in capsys.readouterr().err


def test_two_processes_keep_each_others_runs(tmp_path):
    path = tmp_path / "history.json"
    SessionManager(path).add_run("shared", "x")
    session, other = SessionManager(path), SessionManager(path)
    other.add_run("theirs", "y")
    other.update_run("shared", usage={"input_tokens": 5})
    session.add_run("ours", "z")
    session.update_run("ours", usage={"input_tokens": 7})
    saved = {r["run_id"]: r for r in json.loads(path.read_text())}
    assert list(saved) == ["ours", "theirs", "shared"]
    assert saved["shared"]["usage"] == {"input_tokens": 5}
    assert saved["ours"]["usage"] == {"input_tokens": 7}


def test_two_stretches_add_to_the_same_run(monkeypatch):
    first = context.session_manager
    first.add_run("r", "jobs", usage={"estimated_cost_usd": 1.0, "input_tokens": 100})
    first.update_run("r", sdk_session={"id": "s", "cost": 0.5})
    second = SessionManager(first.history_path)
    a = session_recorder("r", "engineer", "claude", None, None, resume=first.get_run("r"))
    b = session_recorder("r", "engineer", "claude", None, None, resume=second.get_run("r"))
    a.usage({"estimated_cost_usd": 0.25, "input_tokens": 5})
    monkeypatch.setattr(context, "session_manager", second)
    b.usage({"estimated_cost_usd": 0.5, "input_tokens": 10})
    saved = SessionManager(first.history_path).get_run("r")
    assert saved["usage"] == {"estimated_cost_usd": 1.75, "input_tokens": 115}
    assert saved["sdk_session"] == {"id": "s", "cost": 1.25}
    assert not saved.get("earlier_sessions")


def test_two_new_sessions_both_stay_on_the_run(monkeypatch):
    first = context.session_manager
    first.add_run("r", "jobs")
    second = SessionManager(first.history_path)
    a = session_recorder("r", "engineer", "codex", None, None)
    a("a")
    with monkeypatch.context() as other:
        other.setattr(context, "session_manager", second)
        b = session_recorder("r", "engineer", "claude", None, None)
        b("b")
        b.usage({"estimated_cost_usd": 0.5})
    first.save()
    a.usage({"estimated_cost_usd": 0.25})

    saved = SessionManager(first.history_path).get_run("r")
    assert saved["sdk_session"]["id"] == "b" and saved["sdk_session"]["cost"] == 0.5
    assert [session["id"] for session in saved["earlier_sessions"]] == ["a"]
    assert saved["usage"]["estimated_cost_usd"] == 0.75


def test_saving_a_stretch_again_counts_only_new_usage():
    history = context.session_manager
    history.add_run("r", "jobs", usage={"input_tokens": 100})
    record = session_recorder("r", "engineer", "claude", None, None)
    usage = {"estimated_cost_usd": 0.25, "input_tokens": 5}
    record.usage(usage)
    SessionManager(history.history_path).update_run("r", usage_delta={"estimated_cost_usd": None, "input_tokens": 10})
    usage["input_tokens"] += 2
    record.usage(usage)
    record.usage(usage)
    assert SessionManager(history.history_path).get_run("r")["usage"] == {"estimated_cost_usd": None, "input_tokens": 117}


def test_a_session_reopened_under_a_new_id_keeps_its_cost():
    history = context.session_manager
    history.add_run("r", "jobs", usage={"estimated_cost_usd": 2.0})
    history.update_run("r", sdk_session={"id": "old", "sdk": "claude", "cost": 2.0})
    record = session_recorder("r", "engineer", "claude", None, None, resume=history.get_run("r"))
    record("new")
    record.usage({"estimated_cost_usd": 0.25})
    run = SessionManager(history.history_path).get_run("r")
    assert (run["sdk_session"]["id"], run["sdk_session"]["cost"], run["usage"]) == ("new", 2.25, {"estimated_cost_usd": 2.25})


def test_history_is_saved_where_files_cannot_be_locked(monkeypatch):
    monkeypatch.setattr("reverse_api.system.processes.held_lock", lambda path: nullcontext(False))
    history = context.session_manager
    history.add_run("r", "jobs", usage={"input_tokens": 100})
    record = session_recorder("r", "engineer", "claude", None, None)
    record.usage({"input_tokens": 5})
    record.usage({"input_tokens": 7})
    assert SessionManager(history.history_path).get_run("r")["usage"] == {"input_tokens": 107}


def test_an_update_saved_by_another_process_survives_a_later_save(tmp_path):
    path = tmp_path / "history.json"
    a, b = SessionManager(path), SessionManager(path)
    a.add_run("r", "x", usage={"input_tokens": 1})
    b.update_run("r", usage={"input_tokens": 5}, paths={"script_path": "client.py"})
    a.add_run("s", "y")
    saved = {r["run_id"]: r for r in json.loads(path.read_text())}
    assert list(saved) == ["s", "r"]
    assert saved["r"]["usage"] == {"input_tokens": 5} and saved["r"]["paths"] == {"script_path": "client.py"}


@pytest.mark.parametrize("removed", [False, True], ids=["updated", "removed"])
def test_update_run_uses_the_history_at_lock_acquisition(history_path, monkeypatch, removed):
    """Another writer finishes after update_run starts but before it acquires the lock."""
    from reverse_api.system import processes

    writer = SessionManager(history_path)
    writer.add_run("r", "original", model="old", usage={"input_tokens": 1}, paths={"script_path": "old.py"})
    other = SessionManager(history_path)
    held_lock = processes.held_lock

    def finish_other_write(lock):
        monkeypatch.setattr(processes, "held_lock", held_lock)
        if removed:
            history_path.write_text("[]", encoding="utf-8")
        else:
            other.update_run("r", model="new", usage={"input_tokens": 5}, paths={"script_path": "new.py"})
        return held_lock(lock)

    monkeypatch.setattr(processes, "held_lock", finish_other_write)
    writer.update_run("r", usage={"output_tokens": 2}, paths={"har_dir": "har"})

    saved = SessionManager(history_path)
    assert writer.history == saved.history
    if removed:
        assert saved.history == []
    else:
        run = saved.get_run("r")
        assert run["model"] == "new"
        assert run["usage"] == {"input_tokens": 5, "output_tokens": 2}
        assert run["paths"] == {"script_path": "new.py", "har_dir": "har"}


def test_runs_gone_from_the_file_do_not_come_back(tmp_path):
    path = tmp_path / "history.json"
    sm = SessionManager(path)
    sm.add_run("old", "x")
    path.write_text("[]")  # cleared by another process
    sm.add_run("new", "y")
    assert [r["run_id"] for r in json.loads(path.read_text())] == ["new"]


def test_two_processes_that_read_a_corrupt_history_set_it_aside_once(tmp_path):
    path = tmp_path / "history.json"
    path.write_text("[{")
    a, b = SessionManager(path), SessionManager(path)
    a.add_run("a", "x")
    b.add_run("b", "y")
    assert [r["run_id"] for r in json.loads(path.read_text())] == ["b", "a"]
    (backup,) = tmp_path.glob("history.json.corrupt-*")
    assert backup.read_text() == "[{"


def test_a_history_that_cannot_be_read_is_left_as_it_is(tmp_path, monkeypatch, capsys):
    from unittest.mock import Mock

    from reverse_api.runs import session

    path = tmp_path / "history.json"
    path.write_text('[{"run_id": "old", "prompt": "x"}]')
    original = path.read_bytes()
    with monkeypatch.context() as patched:
        patched.setattr(session, "open", Mock(side_effect=PermissionError("denied")), raising=False)
        sm = SessionManager(path)
        sm.add_run("new", "y")
    assert path.read_bytes() == original
    assert not list(tmp_path.glob("history.json.*"))
    assert "not saved" in capsys.readouterr().err

    sm.add_run("newer", "z")  # readable again: what could not be saved is saved now
    assert [r["run_id"] for r in json.loads(path.read_text())] == ["newer", "new", "old"]


def test_a_run_added_again_is_the_latest_again(tmp_path):
    path = tmp_path / "history.json"
    sm = SessionManager(path)
    for run_id in ("a", "b", "a"):
        sm.add_run(run_id, run_id)
    assert [r["run_id"] for r in json.loads(path.read_text())] == ["a", "b"]
    assert [r["run_id"] for r in SessionManager(path).get_history()] == ["a", "b"]


def test_a_save_keeps_what_the_cli_cannot_read(tmp_path):
    """Entries and fields the CLI leaves out when it reads the history stay in the file when another run is saved."""
    path = tmp_path / "history.json"
    entries = [
        {"run_id": "a", "prompt": "a", "usage": {}},
        {"run_id": "b", "prompt": "b", "usage": [1, 2], "paths": {"script_path": 7}},
        {"run_id": "b", "prompt": "b again", "usage": {"estimated_cost_usd": 2.5}},
        {"prompt": "no run id"},
    ]
    path.write_text(json.dumps(entries))
    SessionManager(path).update_run("a", model="m")
    assert json.loads(path.read_text()) == [{"run_id": "a", "prompt": "a", "usage": {}, "model": "m"}, *entries[1:]]


def test_an_update_keeps_the_fields_the_cli_cannot_read(tmp_path):
    path = tmp_path / "history.json"
    path.write_text(json.dumps([{"run_id": "a", "prompt": "a", "usage": [1, 2], "labels": {"x": 1}}]))
    SessionManager(path).update_run("a", model="m")
    assert json.loads(path.read_text()) == [{"run_id": "a", "prompt": "a", "usage": [1, 2], "labels": {"x": 1}, "model": "m"}]


def test_an_update_keeps_an_unreadable_path(tmp_path):
    path = tmp_path / "history.json"
    path.write_text(json.dumps([{"run_id": "r", "paths": {"har_dir": "har", "script_path": 42}}]))
    SessionManager(path).update_run("r", model="m", paths={"scripts_dir": "s"})
    assert json.loads(path.read_text())[0]["paths"] == {"har_dir": "har", "script_path": 42, "scripts_dir": "s"}


def test_a_field_nested_deeper_than_a_copy_can_go_still_loads_and_saves(tmp_path):
    path = tmp_path / "history.json"
    deep = "[" * 900 + "]" * 900
    path.write_text(f'[{{"run_id": "r", "prompt": "p", "usage": {deep}}}, {{"run_id": "s", "prompt": "q"}}]')
    manager = SessionManager(path)
    assert [run["run_id"] for run in manager.get_history()] == ["r", "s"]
    manager.update_run("s", model="m")
    assert path.read_text().count("[") >= 900


def test_what_json_cannot_write_back_leaves_only_what_the_cli_reads(tmp_path):
    path = tmp_path / "history.json"
    original = '[1e400, {"run_id": "r", "prompt": "p", "usage": [[1]]}, {"run_id": "s", "prompt": "q"}]'
    path.write_text(original)
    SessionManager(path).update_run("s", model="m")
    [backup] = tmp_path.glob("history.json.corrupt-*")
    assert backup.read_text() == original  # what is left out is kept beside it

    def refuse(constant):
        raise ValueError(constant)

    saved = json.loads(path.read_text(), parse_constant=refuse)  # strict JSON: no Infinity
    assert [(run["run_id"], run.get("model")) for run in saved] == [("r", None), ("s", "m")]


def test_a_history_nested_deeper_than_json_reads_is_set_aside(tmp_path, capsys):
    path = tmp_path / "history.json"
    original = "[" * 100_000 + "]" * 100_000
    path.write_text(original)
    manager = SessionManager(path)
    assert manager.get_history() == [] and "could not read" in capsys.readouterr().err
    manager.add_run("r", "p")
    [backup] = tmp_path.glob("history.json.corrupt-*")
    assert backup.read_text() == original and [run["run_id"] for run in json.loads(path.read_text())] == ["r"]


def test_a_save_that_fails_keeps_the_update_for_the_next(tmp_path, monkeypatch):
    path = tmp_path / "history.json"
    path.write_text(json.dumps([{"run_id": "r", "prompt": "p", "paths": {"script_path": "old.py"}}]))
    manager = SessionManager(path)
    real_replace = Path.replace

    def fail_once(self, target):
        monkeypatch.setattr(Path, "replace", real_replace)
        raise OSError("disk full")

    monkeypatch.setattr(Path, "replace", fail_once)
    with pytest.raises(OSError):
        manager.update_run("r", paths={"script_path": None}, usage_delta={"input_tokens": 5})
    SessionManager(path).update_run("r", prompt="edited elsewhere", usage_delta={"input_tokens": 10})
    manager.save()
    (saved,) = json.loads(path.read_text())
    assert saved["paths"] == {"script_path": None}
    assert saved["prompt"] == "edited elsewhere"
    assert saved["usage"] == {"input_tokens": 15}


def test_an_update_to_a_run_listed_twice_is_kept(tmp_path):
    path = tmp_path / "history.json"
    path.write_text(json.dumps([{"run_id": "r", "prompt": "new", "usage": {}}, {"run_id": "r", "prompt": "old", "usage": {}}]))
    SessionManager(path).update_run("r", usage={"input_tokens": 5})
    assert [(r["prompt"], r["usage"]) for r in json.loads(path.read_text())] == [("new", {"input_tokens": 5})]


def test_a_run_keeps_its_good_fields_when_another_has_the_wrong_type(tmp_path, capsys):
    """A malformed field costs only that field: the run keeps its run_id and its readable fields."""
    path = tmp_path / "history.json"
    path.write_text(json.dumps([{
        "run_id": "r1",
        "prompt": 42,
        "model": ["claude"],
        "timestamp": "2026-12-21T10:00:00",
        "usage": "oops",
        "paths": ["scripts"],
        "sdk_session": "none",
    }]))

    sm = SessionManager(path)

    assert sm.history == [{"run_id": "r1", "timestamp": "2026-12-21T10:00:00"}]
    assert capsys.readouterr().err == ""


def test_paths_keep_only_text_values(tmp_path):
    """A path field holding another JSON type is dropped, so list, show and run do not build a Path from it."""
    path = tmp_path / "history.json"
    path.write_text(json.dumps([{
        "run_id": "r1",
        "paths": {"script_path": 42, "har_dir": ["har"], "local_path": "client.py"},
    }]))

    sm = SessionManager(path)

    assert sm.history[0]["paths"] == {"local_path": "client.py"}


def test_update_run_fills_usage_and_paths_a_minimal_entry_lacks(tmp_path):
    """A run that has only a run_id can still record what engineer and resume add to it."""
    path = tmp_path / "history.json"
    path.write_text(json.dumps([{"run_id": "r1", "prompt": "jobs"}]))

    SessionManager(path).update_run("r1", usage={"input_tokens": 5}, paths={"script_path": "client.py"})

    (saved,) = json.loads(path.read_text())
    assert saved["usage"] == {"input_tokens": 5}
    assert saved["paths"] == {"script_path": "client.py"}


def test_update_run_replaces_a_malformed_usage_with_the_new_one(tmp_path):
    """An entry whose usage and paths are not objects is updated like one without them."""
    path = tmp_path / "history.json"
    path.write_text(json.dumps([{"run_id": "r1", "prompt": "jobs", "usage": "oops", "paths": "nope"}]))

    SessionManager(path).update_run("r1", usage={"input_tokens": 5}, paths={"script_path": "client.py"})

    (saved,) = json.loads(path.read_text())
    assert saved["usage"] == {"input_tokens": 5}
    assert saved["paths"] == {"script_path": "client.py"}


def test_processes_saving_at_once_keep_each_others_runs(history_path):
    import subprocess
    import sys

    code = (
        "import sys; from pathlib import Path; from reverse_api.runs.session import SessionManager\n"
        "sm = SessionManager(Path(sys.argv[1]))\n"
        "for i in range(10): sm.add_run(f'{sys.argv[2]}-{i}', 'p'); sm.update_run(f'{sys.argv[2]}-{i}', usage={'estimated_cost_usd': 1})"
    )
    writers = [subprocess.Popen([sys.executable, "-c", code, str(history_path), name]) for name in "abcd"]
    assert [writer.wait(timeout=60) for writer in writers] == [0] * 4
    history = SessionManager(history_path).history
    assert len(history) == 40 and all(run["usage"] == {"estimated_cost_usd": 1} for run in history)
