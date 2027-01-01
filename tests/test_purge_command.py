"""`rae purge`: what goes, what never may, and what the other commands say of a purged run."""

import json
import os
import stat
import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from reverse_api.cli import main
from reverse_api.cli.runs import resume_run
from reverse_api.runs import context
from tests.fake_secrets import fake_secret

A, B, C = "aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"


def age(path: Path, days: float = 40.0) -> None:
    """Makes everything under a path look untouched for that long."""
    when = time.time() - days * 86_400
    for folder, _, names in os.walk(path, topdown=False):
        for name in names:
            _date(Path(folder) / name, when)
        os.utime(folder, (when, when))
    _date(path, when)


def _date(path: Path, when: float) -> None:
    if os.utime in os.supports_follow_symlinks:
        os.utime(path, (when, when), follow_symlinks=False)
    elif not path.is_symlink():
        os.utime(path, (when, when))


def write(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture(autouse=True)
def claude(tmp_path, monkeypatch):
    folder = tmp_path / "claude-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(folder))
    return folder / "projects"


@pytest.fixture
def record(app_dir, claude):
    """Leaves what a run leaves: its traffic, conversation, client and line in the history."""

    def make(run_id, base=None, days=40.0, client=True, history=True, session=None, sdk="claude"):
        base, session = base or app_dir / "runs", session or str(uuid.uuid4())
        files = [write(base / "har" / run_id / "recording.har").parent, write(base / "messages" / f"{run_id}.jsonl")]
        files.append(write(claude / "-a-project" / f"{session}.jsonl"))
        if client:
            write(base / "scripts" / run_id / ".env", f"PASSWORD={fake_secret()}")
            files.append(write(base / "scripts" / run_id / "api_client.py", "print([1])").parent)
        for path in files:
            age(path, days)
        if history:
            paths = {"har_dir": str(base / "har" / run_id), **({"script_path": str(base / "scripts" / run_id / "api_client.py")} if client else {})}
            context.session_manager.add_run(run_id, f"jobs of {run_id}", mode="agent", sdk=sdk, paths=paths)
            context.session_manager.update_run(run_id, sdk_session={"id": session, "sdk": sdk, "output_dir": str(base)})
        return files

    return make


def purge(*args, code=0):
    result = CliRunner().invoke(main, ["purge", *args])
    assert result.exit_code == code, (result.output, result.exception)
    return json.loads(result.stdout) if "--json" in args else result.output


def test_the_traffic_and_the_conversation_go_and_the_client_stays(record):
    har, messages, transcript, client = record(A)
    others = record(B)
    said = purge(A, "--yes", "--json")
    assert (said["runs"], said["status"], said["not_removed"]) == ([A], "ok", [])
    assert said["kept_history"] == [A] and set(said["files"]) == {str(p) for p in (har, messages, transcript)}
    assert not har.exists() and not messages.exists() and not transcript.exists()
    assert (client / ".env").exists() and all(path.exists() for path in others)
    run = context.session_manager.get_run(A)
    assert "id" not in run["sdk_session"] and run["sdk_session"]["output_dir"]
    assert purge(A, "--yes", "--json")["runs"] == []


def test_clients_go_with_the_line_of_the_history(record):
    files = record(A)
    record(B)
    purge(A, "--clients", "--yes")
    assert not any(path.exists() for path in files)
    assert [run["run_id"] for run in json.loads(context.session_manager.history_path.read_text())] == [B]


def test_a_run_without_a_client_loses_its_line(record):
    record(A, client=False)
    purge("--all", "--yes")
    assert context.session_manager.get_run(A) is None
    context.session_manager.add_run(A, "history only")
    purge("--all", "--clients", "--yes")
    assert not context.session_manager.get_run(A)


def test_a_look_removes_nothing(record):
    files = record(A)
    said = purge("--all", "--clients", "--dry-run", "--json")
    assert said["dry_run"] and said["runs"] == [A] and said["bytes"] > len("print([1])")
    assert A in purge("--all", "--dry-run") and all(path.exists() for path in files)


@pytest.mark.parametrize("args", [
    ["--yes"], [A, "--all", "--yes"], ["--all", "--json"], ["--all"], ["nosuchrun", "--yes"], ["", "--yes"], ["*", "--yes"], ["..", "--yes"],
    [A[:6], "--yes"], ["é", "--yes"], [f"{A}/../{B}", "--yes"],
])  # fmt: skip
def test_what_is_not_clear_removes_nothing(record, args):
    files = [*record(A), *record(B)]
    purge(*args, code=2)
    assert all(path.exists() for path in files)


def test_an_id_that_starts_another_takes_only_its_own(record):
    record("job")
    longer = record("job-1")
    purge("job", "--clients", "--yes")
    assert all(path.exists() for path in longer)


def test_the_folders_of_the_user_are_not_runs(record, tmp_path):
    """The output folder is a project with its own docs, scripts and captures."""
    project = tmp_path / "project"
    mine = [
        write(project / "scripts" / name / "main.py")
        for name in ("deploy", "release", "0123456789ab")  # the last is named after a commit
    ]
    for name in ("docs/guide/a.md", "har/mine/a.har", "har/a.har", "messages/chat.jsonl", "tmp-cache-01234567/a", "batch/today/a",
                 "checks/lint/a.json", f"src/{A}/a.py"):  # fmt: skip
        mine.append(write(project / name))
    files, unlisted = record(A, project), record(B, project, history=False)[:2]
    age(project)
    said = purge("--all", "--clients", "--yes", "--json", "-o", str(project))
    assert said["runs"] == [A] and not any(path.exists() for path in files)
    assert all(path.exists() for path in [*mine, *unlisted]) and {str(path) for path in unlisted} <= set(said["kept"])


def test_a_run_known_in_one_folder_names_nothing_in_another(record, tmp_path):
    project = tmp_path / "project"
    nonstandard = record("demo")
    record(A, project)
    mine = write(project / "scripts" / "demo" / "main.py")
    purge("--all", "--clients", "--yes")
    assert mine.exists() and not (project / "scripts" / A).exists()
    assert all(path.exists() for path in (nonstandard[0], nonstandard[1], nonstandard[3]))


def test_a_history_that_was_tampered_with_leads_nowhere(record, tmp_path, claude, app_dir):
    record(A)
    outside = [write(tmp_path / "har" / "x" / "a"), write(tmp_path / "scripts" / "x" / "a")]
    outside.append(write(claude / "-a-project" / "2026-12-25T17-01-02.jsonl"))
    outside.append(write(app_dir / "codex" / "sessions" / "2026" / f"rollout-2026-12-25T17-01-02-{uuid.uuid4()}.jsonl"))
    outside.append(write(claude / "-a-project" / "memory" / "notes.md"))
    for path in outside:
        age(path)
    history = context.session_manager
    for run_id, session, har in [
        ("..", {"id": "*" * 36}, "/"),
        ("x", {"id": "2026-12-25T17-01-02", "sdk": "codex"}, str(tmp_path / "other" / "x")),
        ("memory", {"id": "memory"}, "har/memory"),
        ("d" * 12, {"id": "../../../../claude-config"}, str(tmp_path / "har" / "x" / "y")),
    ]:
        history.add_run(run_id, "", paths={"har_dir": har})
        history.update_run(run_id, sdk_session=session)
    purge("--all", "--clients", "--yes")
    assert all(path.exists() for path in outside)


@pytest.mark.skipif(os.name == "nt", reason="links need a right on Windows")
def test_links_inside_a_run_are_never_followed(record, tmp_path, app_dir):
    kept = write(tmp_path / "elsewhere" / "sub" / "a.txt")
    har = record(A)[0]
    (har / "out").symlink_to(kept.parent, target_is_directory=True)
    age(har)
    purge(A, "--clients", "--yes")
    assert kept.exists() and not har.exists()
    (har.parent / B).symlink_to(kept.parent, target_is_directory=True)
    message = app_dir / "runs" / "messages" / f"{C}.jsonl"
    message.symlink_to(kept)
    for rid, link in [(B, har.parent / B), (C, message)]:
        assert str(link) in purge(rid, "--yes", code=1) and link.is_symlink() and kept.exists()


def test_a_run_still_going_is_left_alone(record, app_dir):
    fresh = record(A, days=0)
    waiting = record(B, days=10 / 1440)
    age(write(app_dir / "runs" / f"tmp-{B}-01234567" / "a").parent, 10 / 1440)
    ahead = record(C, days=-400)  # a clock that was wrong
    said = purge("--all", "--yes", "--json")
    assert (sorted(said["still_running"]), said["runs"]) == ([A, B], [C])
    assert all(path.exists() for path in [*fresh, *waiting]) and not ahead[0].exists()
    purge(A, "--yes", code=1)


def test_older_than_goes_by_the_last_change(record):
    old, new = record(A, days=40), record(B, days=3)
    assert purge("--older-than", "30", "--yes", "--json")["runs"] == [A]
    assert not old[0].exists() and new[0].exists()
    assert purge("--older-than", "0", "--yes", "--json")["runs"] == [B]
    context.session_manager.add_run(C, "", timestamp=(datetime.now() - timedelta(days=2)).isoformat())
    assert C not in purge("--older-than", "30", "--clients", "--dry-run", "--json")["runs"]


def test_a_client_still_in_use_is_not_old(record, app_dir):
    record(A)
    age(write(app_dir / "runs" / "checks" / A / "a.json").parent, 1)
    assert purge("--older-than", "30", "--clients", "--dry-run", "--json")["runs"] == []
    assert purge("--older-than", "30", "--dry-run", "--json")["runs"] == []


def test_a_conversation_two_runs_share_goes_with_the_last(record):
    session = str(uuid.uuid4())
    transcript = record(A, session=session)[2]
    record(B, session=session)
    purge(A, "--yes")
    assert transcript.exists()
    purge(B, "--yes")
    assert not transcript.exists()


def test_the_conversations_kept_by_codex_go(record, app_dir):
    session = str(uuid.uuid4())
    record(A, session=session, sdk="codex")
    mine = write(app_dir / "codex" / "sessions" / "2026" / "01" / "02" / f"rollout-2026-01-02T03-04-05-{session}.jsonl")
    other = write(mine.with_name(f"rollout-2026-01-02T03-04-05-{uuid.uuid4()}.jsonl"))
    for path in (mine, other):
        age(path)
    purge(A, "--yes")
    assert not mine.exists() and other.exists()


def test_what_belongs_to_no_run_goes_with_all(record, app_dir):
    record(A)
    batch = write(app_dir / "runs" / "batch" / "20260102-030405-abcdef" / "0000.log").parent
    vault = write(app_dir / "vaults" / uuid.uuid4().hex / "values.jsonl", fake_secret()).parent
    live = write(app_dir / "vaults" / uuid.uuid4().hex / "values.jsonl").parent
    backup = write(app_dir / "history.json.corrupt-20260102-030405-000001")
    settings = write(app_dir / "sandbox" / A / "settings.json")
    for path in (batch, vault, backup, settings.parent):
        age(path)
    purge(A, "--yes")
    assert batch.exists() and vault.exists() and backup.exists() and not settings.exists()
    purge("--all", "--yes")
    assert not batch.exists() and not vault.exists() and backup.exists() and live.exists()
    purge("--all", "--clients", "--yes")
    assert not backup.exists()


def test_files_that_are_only_read_only_go(record):
    har, *_ = record(A)
    locked = write(har / "cache" / "a.bin")
    locked.chmod(stat.S_IRUSR)
    locked.parent.chmod(stat.S_IRUSR | stat.S_IXUSR)
    age(har)
    purge(A, "--yes")
    assert not har.exists()


def test_what_could_not_be_removed_is_said_and_the_run_is_kept(record):
    files = record(A)
    record(B)

    def fails(self, **_):
        raise PermissionError(13, "in use")

    with patch.object(Path, "unlink", fails):  # the messages: a file of its own
        said = purge(A, "--clients", "--yes", "--json", code=1)
    assert said["status"] == "error" and said["error_kind"] == "permission_denied" and str(files[1]) in said["not_removed"][0]
    assert context.session_manager.get_run(A) and files[1].exists()
    assert purge(A, "--clients", "--yes", "--json")["status"] == "ok"
    assert not context.session_manager.get_run(A)


def test_a_client_that_stayed_keeps_its_line(record):
    client = record(A)[3]
    from reverse_api.runs import purge as removal

    def rmtree(path):
        return [f"{path}: in use"] if path == client else real(path)

    real = removal._rmtree
    with patch.object(removal, "_rmtree", rmtree):
        purge(A, "--clients", "--yes", code=1)
    assert context.session_manager.get_run(A)


def test_a_stop_in_the_middle_leaves_each_run_whole_or_gone(record):
    from reverse_api.cli import purge as command

    runs = {run_id: record(run_id) for run_id in (A, B, C)}
    seen = []

    def remove(paths):
        seen.append(1)
        if len(seen) == 2:
            raise KeyboardInterrupt
        return real(paths)

    real = command.remove
    with patch.object(command, "remove", remove):
        said = purge("--all", "--yes", "--json", code=130)
    assert said["runs"] == [A] and said["error_kind"] == "interrupted" and said["not_removed"] == [B, C]
    assert "id" not in context.session_manager.get_run(A)["sdk_session"]
    for run_id in (B, C):
        assert context.session_manager.get_run(run_id)["sdk_session"]["id"] and runs[run_id][0].exists()


@pytest.mark.parametrize("sdk", ["opencode", "cursor", "copilot", "agy", "hermes"])
def test_the_engines_that_keep_their_own_copy_are_named(record, sdk):
    record(A, sdk=sdk)
    assert purge("--all", "--clients", "--dry-run", "--json")["conversation_copies"] == [sdk]
    assert f"{sdk} may keep a copy" in purge("--all", "--clients", "--yes")


def test_a_damaged_history_stops_removal(record, app_dir):
    har = record(A)[0]
    context.session_manager.history_path.write_text("{")
    context.session_manager.load()
    said = purge("--all", "--yes", "--json", code=1)
    assert "history.json" in str(said["not_removed"]) and har.exists()


def test_the_other_commands_are_clear_about_a_purged_run(record):
    files = record(A)
    purge(A, "--yes")
    assert files[3].exists() and "har_dir" not in context.session_manager.get_run(A)["paths"]
    assert resume_run(A) is None
    (files[3] / "api_client.py").unlink()
    for command, code, words in [
        (["list"], 0, A),
        (["show", A], 0, A),
        (["check", A, "--json"], 1, "No runnable scripts"),
        (["engineer", A, "--json"], 2, "has no HAR"),
    ]:
        result = CliRunner().invoke(main, command)
        assert (result.exit_code, words in result.output) == (code, True), (command, result.output, result.exception)
    purge(A, "--clients", "--yes")
    assert A not in CliRunner().invoke(main, ["list"]).output
    result = CliRunner().invoke(main, ["check", A, "--json"])
    assert result.exit_code == 2 and "No run matching" in json.loads(result.stdout)["error"]


def test_many_runs_go_with_one_write_of_the_history(record, monkeypatch):
    runs = [f"{n:012x}" for n in range(1, 9)]
    for run_id in runs:
        record(run_id)
    writes = []
    save = Path.replace
    monkeypatch.setattr(Path, "replace", lambda self, target: (writes.append(target), save(self, target))[1])
    assert len(purge("--all", "--clients", "--yes", "--json")["runs"]) == 8
    assert writes == [context.session_manager.history_path] and json.loads(context.session_manager.history_path.read_text()) == []


def test_the_recordings_of_a_reopened_run_go_with_it(record, app_dir):
    record(A)
    record(B)
    later = write(app_dir / "runs" / "har" / f"{A}-1766600000-0a1b2c" / "recording.har").parent
    other = write(app_dir / "runs" / "har" / f"{B}-1766600000-0a1b2c" / "recording.har").parent
    age(later), age(other)
    assert purge(A, "--yes", "--json")["runs"] == [A]
    assert not later.exists() and other.exists()


def test_many_conversations_are_forgotten_with_few_reads_of_the_history(record, monkeypatch):
    runs = [f"{n:012x}" for n in range(1, 9)]
    for run_id in runs:
        record(run_id)
    reads = []
    read = type(context.session_manager)._read_raw
    monkeypatch.setattr(type(context.session_manager), "_read_raw", lambda self: (reads.append(1), read(self))[1])
    purge("--all", "--yes")
    assert len(reads) == 2  # for the preview and again under the lock
    assert not any("id" in run["sdk_session"] for run in json.loads(context.session_manager.history_path.read_text()))


@pytest.mark.parametrize("sdk", ["claude", "codex"])
def test_the_folders_of_an_sdk_are_read_once_for_all_the_runs(record, monkeypatch, app_dir, claude, sdk):
    """Each run used to read every folder again: minutes for a few hundred runs and projects."""
    transcripts = []
    for n in range(1, 9):
        session = str(uuid.uuid4())
        record(f"{n:012x}", session=session, sdk=sdk)
        day = app_dir / "codex" / "sessions" / "2026" / "01" / f"{n:02}"
        folder, name = (claude / f"-project-{n}", session) if sdk == "claude" else (day, f"rollout-2026-01-02T03-04-05-{session}")
        transcripts.append(write(folder / f"{name}.jsonl"))
        age(folder)
    root, looks = str(claude if sdk == "claude" else app_dir / "codex"), []
    lstat = Path.lstat
    monkeypatch.setattr(Path, "lstat", lambda self: (looks.append(1) if str(self) == root else None, lstat(self))[1])
    said = purge("--all", "--dry-run", "--json")
    assert set(map(str, transcripts)) <= set(said["files"])
    assert len(looks) < 100  # a few for each file found, none for each pair of a run and a folder


@pytest.mark.skipif(sys.platform == "win32" or not getattr(os, "geteuid", lambda: 0)(), reason="needs a folder its owner cannot list")
def test_a_project_that_cannot_be_listed_keeps_nothing_from_going(record, claude):
    """Its conversations can still be reached by their names."""
    session = str(uuid.uuid4())
    inside, elsewhere = record(A, session=session)[2], record(B)[2]
    closed = claude / "-closed"
    closed.mkdir()
    inside = inside.rename(closed / inside.name)
    closed.chmod(0o111)
    try:
        said = purge("--all", "--dry-run", "--json")
    finally:
        closed.chmod(0o700)
    assert said["runs"] == [A, B] and {str(inside), str(elsewhere)} <= set(said["files"])


def test_a_finished_run_whose_browser_recorded_nothing_goes(app_dir, record):
    har, messages, *_ = record(A, days=600 / 86_400)
    (har / "recording.har").unlink()
    age(har, days=700 / 86_400)
    assert purge(A, "--yes", "--json")["runs"] == [A] and not har.exists() and not messages.exists()


def test_a_browser_opened_after_the_conversation_may_still_be_waiting(app_dir, record):
    _, messages, *_ = record(A)
    later = app_dir / "runs" / "har" / f"{A}-1766600000-0a1b2c"
    later.mkdir()
    age(later, days=600 / 86_400)
    purge(A, "--yes", code=1)
    assert later.exists() and messages.exists()


@pytest.mark.parametrize("args", [["run", A], ["run", A, "--json"], ["check", A, "--json"]])
def test_the_lock_covers_client_execution(record, args):
    from types import SimpleNamespace

    from reverse_api.runs.files import available, run_lock

    files = record(A)
    seen = []

    def running(*args, **kwargs):
        seen.append(available(run_lock(A)))
        return SimpleNamespace(args=args[0], returncode=0, stdout="[1]", stderr="")

    venv = SimpleNamespace(is_ready=True, dir=files[3], python="python")
    with (
        patch("reverse_api.cli.run.SharedVenv.under", return_value=venv),
        patch("subprocess.run", running), patch("reverse_api.cli.run._start", running),
    ):
        result = CliRunner().invoke(main, args)
    assert not result.exception and seen == [False] and available(run_lock(A)), result.output


def test_a_client_without_a_finished_script_keeps_its_output_folder(tmp_path):
    from reverse_api.runs.session import run_output_dir

    har = write(tmp_path / "har" / A / "recording.har")
    client = write(tmp_path / "scripts" / A / ".env", fake_secret())
    context.session_manager.add_run(A, "jobs", paths={"har_dir": str(har.parent)})
    age(tmp_path)
    purge(A, "--yes")
    run = context.session_manager.get_run(A)
    assert "har_dir" not in run["paths"] and run_output_dir(run) == str(tmp_path) and client.exists()
    purge(A, "--yes", "--clients")
    assert not client.exists() and not context.session_manager.get_run(A)
