"""`rae purge`: what lies next to a run's files, and the conversations it shares or left behind."""

import json
import os
import uuid

import pytest

from reverse_api.checks.health import shape_of
from reverse_api.runs import context
from reverse_api.runs.ownership import record_outputs
from reverse_api.runs.records import session_recorder
from reverse_api.runs.session import EARLIER_SESSIONS, SessionManager
from tests.test_purge_command import A, B, age, claude, purge, record, write  # noqa: F401

BATCH = "20261213-002211-abcdef"


@pytest.fixture
def project(tmp_path):
    return tmp_path / "project"


def test_folders_of_the_user_that_bear_the_id_of_a_run_stay(record, project):  # noqa: F811
    files = record(A, project)
    files[1].unlink()
    mine = [
        write(project / "messages" / f"{A}.jsonl" / "notes.txt"),
        write(project / "checks" / A / "expected.json"),
        write(project / "checks" / A / "cases" / "0123456789abcdef.json"),
        write(project / "har" / f"{A}-1766600000-0a1b2c" / "notes.txt"),
        write(project / "docs" / A / "guide.md"),
        write(project / f"tmp-{A}-01234567" / "a"),
        write(project / f"tmp-{A}-89abcdef"),
    ]
    age(project)
    said = purge("--all", "--clients", "--yes", "--json", "-o", str(project))
    assert all(path.exists() for path in mine) and not files[0].exists() and not files[3].exists()
    named = {project / "messages" / f"{A}.jsonl", project / "checks" / A, mine[3].parent, mine[4].parent, mine[5].parent, mine[6]}
    assert {str(path) for path in named} == set(said["kept"]) and said["runs"] == [A]


def test_of_a_mixed_folder_only_the_files_of_rae_go(record, project):  # noqa: F811
    record(A, project)
    checks = project / "checks" / A
    check = json.dumps({"at": "2026-01-02T03:04:05", "shape": shape_of([])})
    kept, last = write(checks / "expected.json"), write(checks / "0123456789abcdef.json", check)
    age(project)
    said = purge(A, "--clients", "--yes", "--json", "-o", str(project))
    assert kept.exists() and not last.exists() and said["kept"] == [str(checks)]


def test_the_checks_there_stay_with_the_client(record, project):  # noqa: F811
    record(A, project)
    last = write(project / "checks" / A / "0123456789abcdef.json")
    age(project)
    purge(A, "--yes")
    assert last.exists()


@pytest.mark.skipif(os.name == "nt", reason="links need a right on Windows")
def test_a_link_there_is_not_removed(record, project, tmp_path):  # noqa: F811
    said_in = record(A, project)[1]
    said_in.unlink()
    said_in.symlink_to(write(tmp_path / "mine.jsonl"))
    (project / "checks").mkdir()
    (project / "checks" / A).symlink_to(write(tmp_path / "answers" / "0123456789abcdef.json").parent, target_is_directory=True)
    age(project)
    said = purge(A, "--clients", "--yes", "--json", "-o", str(project))
    assert said_in.is_symlink() and (tmp_path / "answers" / "0123456789abcdef.json").exists()
    assert {str(said_in), str(project / "checks" / A)} <= set(said["kept"])


@pytest.mark.parametrize("scope", [True, False])
def test_the_logs_of_a_batch_go_with_the_runs_it_ran_there(record, project, scope):  # noqa: F811
    record(A, project)
    folder = project / "batch" / BATCH
    ours = [write(folder / "0000.json", json.dumps({"run_id": A, "status": "ok"})), write(folder / "0000.log")]
    ours.append(write(folder / "results.jsonl", json.dumps({"index": 0, "run_id": A, "log_path": str(ours[1])}) + "\n"))
    other = write(project / "batch" / "20261213-002211-fedcba" / "results.jsonl", json.dumps({"run_id": B}) + "\n")
    age(project)
    options = ["-o", str(project)] if scope else []
    said = purge("--all", "--clients", "--yes", "--json", *options)
    assert not folder.exists() and other.exists() and said["kept"] == [str(other.parent)]
    assert set(said["other_files"]) == {str(path) for path in ours}


def test_a_note_in_a_batch_keeps_its_folder(record, project):  # noqa: F811
    record(A, project)
    folder = project / "batch" / BATCH
    row = {"run_id": A, "index": 0, "log_path": str(folder / "0000.log")}
    ours, note = write(folder / "results.jsonl", json.dumps(row)), write(folder / "notes.md")
    age(project)
    assert purge("--all", "--yes", "--json")["kept"] == [str(note.parent)] and note.exists() and not ours.exists()


@pytest.mark.parametrize("line", [{"index": 0}, {"index": 2025.0}, {"index": "2025"}, {"index": True}, {"index": -1}, {}])
def test_of_a_batch_only_the_files_of_the_jobs_it_lists_go(record, project, line):  # noqa: F811
    record(A, project)
    folder = project / "batch" / BATCH
    lines = [
        {**line, "event": "result", "run_id": A, "log_path": "x"},
        {"index": 1, "run_id": A, "log_path": str(folder / "0001.log")},
    ]
    listed = [write(folder / "results.jsonl", "".join(json.dumps(one) + "\n" for one in lines)), write(folder / "0001.log")]
    mine = [write(folder / name) for name in ("2025.json", "2026.log", "00001.json", "0001.txt")]
    age(project)
    said = purge("--all", "--yes", "--json")
    assert all(path.exists() for path in mine) and not any(path.exists() for path in listed) and said["kept"] == [str(folder)]


def test_of_a_recording_folder_only_the_files_of_rae_go(record, project):  # noqa: F811
    folder = record(A, project)[0]
    har = folder / "recording.har"
    ours = [har, write(folder / "metadata.json", json.dumps({"run_id": A, "har_file": str(har)}))]
    ours += [write(folder / f"{'0a' * 20}.json"), write(folder / f"{'0b' * 20}.dat")]
    entries = [{"response": {"content": {"_file": path.name}}} for path in ours[2:]]
    write(har, json.dumps({"log": {"entries": entries}}))
    mine = [write(folder / name) for name in ("my-notes.md", "page.html", f"{'0c' * 20}/a.json", "copy/recording.har")]
    age(project)
    said = purge("--all", "--clients", "--yes", "--json", "-o", str(project))
    assert all(path.exists() for path in mine) and not any(path.exists() for path in ours)
    assert (said["runs"], said["kept"]) == ([A], [str(folder)])


def test_an_empty_recording_folder_goes(project):
    folder = project / "har" / A
    folder.mkdir(parents=True)
    context.session_manager.add_run(A, "", paths={"har_dir": str(folder)}, timestamp="2026-01-02T03:04:05")
    age(project)
    assert purge(A, "--yes", "--json")["runs"] == [A] and not folder.exists()


def test_the_question_says_that_the_whole_folder_of_a_client_goes(record, project):  # noqa: F811
    client = record(A, project)[3]
    note = write(client / "notes.md")
    record_outputs(A, project, [client], {})
    mine = write(client / "personal.md")
    age(client)
    assert "the whole folders of the clients, with all you put in them" in " ".join(purge(A, "--clients", "--dry-run").split())
    assert "clients, with all" not in " ".join(purge(A, "--dry-run").split())
    purge(A, "--clients", "--yes")
    assert not note.exists()
    assert mine.exists()


@pytest.mark.parametrize("first", [A, B])
def test_a_run_that_keeps_its_conversation_frees_no_other(record, project, tmp_path, first):  # noqa: F811
    """B was recorded here and engineered again elsewhere, in the conversation it shares with A."""
    session, other = str(uuid.uuid4()), tmp_path / "other"
    for run_id in (first, A if first == B else B):
        transcript = record(run_id, project, session=session)[2]
    context.session_manager.update_run(B, sdk_session={"id": session, "sdk": "claude", "output_dir": str(other)})
    look = purge("--all", "--dry-run", "--json", "-o", str(project))
    done = purge("--all", "--yes", "--json", "-o", str(project))
    assert set(done["runs"]) == {A, B} and transcript.exists() and look["bytes"] == done["bytes"]
    assert context.session_manager.get_run(B)["sdk_session"]["id"] == session
    purge(B, "--yes")
    assert not transcript.exists()


def engineer_again(run_id, sdk, session, folder=None):
    session_recorder(run_id, "agent", sdk, "a-model", folder)(session)


def test_every_conversation_a_run_had_goes(record, app_dir, claude):  # noqa: F811
    first = record(A)[2]
    second = str(uuid.uuid4())
    rollout = write(app_dir / "codex" / "sessions" / "2026" / "01" / "02" / f"rollout-2026-01-02T03-04-05-{second}.jsonl")
    engineer_again(A, "codex", second)
    third = str(uuid.uuid4())
    transcript = write(claude / "-a-project" / f"{third}.jsonl")
    engineer_again(A, "claude", third)
    engineer_again(A, "claude", third)
    run = context.session_manager.get_run(A)
    assert [(one["sdk"], one["id"]) for one in run[EARLIER_SESSIONS]] == [("claude", first.stem), ("codex", second)]
    for path in (rollout, transcript):
        age(path)
    purge(A, "--yes")
    assert not any(path.exists() for path in (first, rollout, transcript))
    run = context.session_manager.get_run(A)
    assert run[EARLIER_SESSIONS] == [] and "id" not in run["sdk_session"]


def test_an_earlier_conversation_that_another_run_has_stays(record):  # noqa: F811
    session = str(uuid.uuid4())
    transcript = record(A, session=session)[2]
    record(B, session=session)
    engineer_again(A, "claude", str(uuid.uuid4()))
    purge(B, "--yes")
    assert transcript.exists()
    purge(A, "--yes")
    assert not transcript.exists()


def test_an_earlier_conversation_of_another_folder_stays_and_is_still_known(record, project, tmp_path, claude):  # noqa: F811
    first = record(A, project)[2]
    last = write(claude / "-a-project" / f"{uuid.uuid4()}.jsonl")
    age(last)
    engineer_again(A, "claude", last.stem, str(tmp_path / "other"))
    purge(A, "--clients", "--yes", "-o", str(tmp_path / "other"))
    run = context.session_manager.get_run(A)
    assert first.exists() and not last.exists() and [one["id"] for one in run[EARLIER_SESSIONS]] == [first.stem] and "id" not in run["sdk_session"]
    purge(A, "--clients", "--yes")
    assert not first.exists() and context.session_manager.get_run(A) is None


@pytest.mark.parametrize("earlier", [None, "x", {"id": "x"}, ["x", None, {"id": 5}, {"id": "../../x"}, {"sdk": "claude"}]])
def test_a_line_with_damaged_earlier_sessions_is_read(record, earlier):  # noqa: F811
    transcript = record(A)[2]
    path = context.session_manager.history_path
    lines = json.loads(path.read_text())
    lines[0][EARLIER_SESSIONS] = earlier
    path.write_text(json.dumps(lines))
    context.session_manager = SessionManager(path)
    engineer_again(A, "claude", str(uuid.uuid4()))
    assert transcript.exists()
    purge(A, "--yes")
    assert not transcript.exists()


def test_files_beside_a_job_that_never_started_stay(record, project):  # noqa: F811
    record(A, project)
    folder = project / "batch" / BATCH
    lines = [{"index": 0, "run_id": A, "log_path": "x"}, {"index": 1, "log_path": None}]
    write(folder / "results.jsonl", "".join(json.dumps(line) + "\n" for line in lines))
    mine = [write(folder / name) for name in ("0001.json", "0001.log")]
    age(project)
    purge("--all", "--yes")
    assert all(path.exists() for path in mine)


@pytest.mark.parametrize("text", ["x", "[]", '{"title": "mine"}'])
def test_a_metadata_file_of_the_user_stays(record, project, text):  # noqa: F811
    mine = write(record(A, project)[0] / "metadata.json", text)
    age(project)
    purge("--all", "--yes")
    assert mine.exists()
