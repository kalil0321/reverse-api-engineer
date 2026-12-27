"""`rae purge`: what lies next to a run's files, and the conversations it shares or left behind."""

import json
import os
import uuid

import pytest

from reverse_api.checks.health import shape_of
from reverse_api.runs import context
from reverse_api.runs.records import session_recorder
from reverse_api.runs.session import EARLIER_SESSIONS, SessionManager
from tests.test_purge_command import A, B, age, claude, purge, record, write  # noqa: F401

BATCH = "20261213-002211-abcdef"


@pytest.fixture
def project(tmp_path):
    return tmp_path / "project"


def test_only_the_generated_names_and_file_types_go(record, project):  # noqa: F811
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
    assert all(mine[i].exists() for i in (0, 4, 6))
    assert not any(p.exists() for p in [*files[::2], files[3], mine[1], mine[2], mine[3], mine[5]])
    assert said["runs"] == [A] and not said["kept"]


def test_the_whole_checks_folder_goes(record, project):  # noqa: F811
    record(A, project)
    checks = project / "checks" / A
    check = json.dumps({"at": "2026-01-02T03:04:05", "shape": shape_of([])})
    kept, last = write(checks / "expected.json"), write(checks / "0123456789abcdef.json", check)
    age(project)
    said = purge(A, "--clients", "--yes", "--json", "-o", str(project))
    assert not kept.exists() and not last.exists() and not checks.exists() and not said["kept"]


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
    said = purge(A, "--clients", "--yes", "--json", "-o", str(project), code=1)
    assert said_in.is_symlink() and (tmp_path / "answers" / "0123456789abcdef.json").exists()
    assert str(said_in) in str(said["not_removed"])
    said_in.unlink()
    assert str(project / "checks" / A) in str(purge(A, "--clients", "--yes", "--json", code=1)["not_removed"])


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
    assert said["other_files"] == [str(folder)] and not any(p.exists() for p in ours)


@pytest.mark.parametrize("batch", [True, False])
def test_results_copied_to_another_project_do_not_give_its_folder_away(record, project, tmp_path, batch):  # noqa: F811
    record(A, project)
    if batch:
        run = context.session_manager.get_run(A)
        write(project / "batch" / BATCH / "results.jsonl", json.dumps({"index": 0, "run_id": A}) + "\n")
        context.session_manager.update_run(A, paths={**run["paths"], "batch_dir": str(project / "batch" / BATCH)})
    other = tmp_path / "other project"
    copied = write(other / "batch" / BATCH / "results.jsonl", json.dumps({"index": 0, "run_id": A}) + "\n")
    age(project)
    age(other)
    said = purge("--all", "--yes", "--json", "-o", str(other))
    assert copied.exists() and said["kept"] == [str(copied.parent)]


def test_a_note_in_a_batch_goes_too(record, project):  # noqa: F811
    record(A, project)
    folder = project / "batch" / BATCH
    row = {"run_id": A, "index": 0, "log_path": str(folder / "0000.log")}
    ours, note = write(folder / "results.jsonl", json.dumps(row)), write(folder / "notes.md")
    age(project)
    assert purge("--all", "--yes", "--json")["other_files"] == [str(folder)] and not note.exists() and not ours.exists()


@pytest.mark.parametrize("line", [{"index": 0}, {"index": 2025.0}, {"index": "2025"}, {"index": True}, {"index": -1}, {}])
def test_batch_indexes_do_not_decide_which_files_go(record, project, line):  # noqa: F811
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
    assert not any(path.exists() for path in mine + listed) and said["other_files"] == [str(folder)]


def test_the_whole_recording_folder_goes(record, project):  # noqa: F811
    folder = record(A, project)[0]
    har = folder / "recording.har"
    ours = [har, write(folder / "metadata.json", json.dumps({"run_id": A, "har_file": str(har)}))]
    ours += [write(folder / f"{'0a' * 20}.json"), write(folder / f"{'0b' * 20}.dat")]
    entries = [{"response": {"content": {"_file": path.name}}} for path in ours[2:]]
    write(har, json.dumps({"log": {"entries": entries}}))
    mine = [write(folder / name) for name in ("my-notes.md", "page.html", f"{'0c' * 20}/a.json", "copy/recording.har")]
    age(project)
    said = purge("--all", "--clients", "--yes", "--json", "-o", str(project))
    assert not any(path.exists() for path in mine + ours) and not folder.exists()
    assert (said["runs"], said["kept"]) == ([A], [])


def test_an_empty_recording_folder_goes(project):
    folder = project / "har" / A
    folder.mkdir(parents=True)
    context.session_manager.add_run(A, "", paths={"har_dir": str(folder)}, timestamp="2026-01-02T03:04:05")
    age(project)
    assert purge(A, "--yes", "--json")["runs"] == [A] and not folder.exists()


def test_the_question_says_that_the_whole_folder_of_a_client_goes(record, project):  # noqa: F811
    client = record(A, project)[3]
    note = write(client / "notes.md")
    mine = write(client / "personal.md")
    age(client)
    assert "the whole folders of the clients, with all you put in them" in " ".join(purge(A, "--clients", "--dry-run").split())
    assert "clients, with all" not in " ".join(purge(A, "--dry-run").split())
    purge(A, "--clients", "--yes")
    assert not note.exists()
    assert not mine.exists()


@pytest.mark.parametrize("first", [A, B])
def test_a_run_that_keeps_its_conversation_frees_no_other(record, project, tmp_path, first):  # noqa: F811
    """B was recorded here and engineered again elsewhere, in the conversation it shares with A."""
    session, other = str(uuid.uuid4()), tmp_path / "other"
    for run_id in (first, A if first == B else B):
        transcript = record(run_id, project, session=session)[2]
    other.mkdir()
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
    (tmp_path / "other").mkdir()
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


def test_files_beside_a_job_that_never_started_go_with_the_batch(record, project):  # noqa: F811
    record(A, project)
    folder = project / "batch" / BATCH
    lines = [{"index": 0, "run_id": A, "log_path": "x"}, {"index": 1, "log_path": None}]
    write(folder / "results.jsonl", "".join(json.dumps(line) + "\n" for line in lines))
    mine = [write(folder / name) for name in ("0001.json", "0001.log")]
    age(project)
    purge("--all", "--yes")
    assert not any(path.exists() for path in mine) and not folder.exists()


@pytest.mark.parametrize("text", ["x", "[]", '{"title": "mine"}'])
def test_the_metadata_format_does_not_matter(record, project, text):  # noqa: F811
    mine = write(record(A, project)[0] / "metadata.json", text)
    age(project)
    purge("--all", "--yes")
    assert not mine.exists()


@pytest.mark.parametrize("sdk", ["claude", "codex", "antigravity"])
def test_only_exact_transcript_names_and_regular_files_go(record, app_dir, claude, sdk):  # noqa: F811
    sid = str(uuid.uuid4())
    record(A, session=sid, sdk=sdk)
    filename = f"rollout-2026-01-02T03-04-05-{sid}.jsonl"
    folder, name = {
        "claude": (claude / "-a-project", f"{sid}.jsonl"),
        "codex": (app_dir / "codex" / "sessions" / "2026" / "01" / "02", filename),
        "antigravity": (app_dir / "antigravity_sessions", f"{sid}.pb"),
    }[sdk]
    transcript = write(folder / name)
    mine = [write(folder / sid / "notes.txt"), write(folder / f"{sid}.notes" / "notes.txt"), write(folder / f"rollout-prefix{sid}.jsonl")]
    mine.extend([write(folder / f"{sid}.txt"), write(folder / "unrelated" / name), write(folder / f"other-{name}")])
    if sdk == "codex":
        mine.extend(write(parent / name) for parent in (folder.parent, folder.parents[2]))
        age(folder.parents[2])
    age(folder)
    purge(A, "--clients", "--yes")
    assert not transcript.exists() and all(p.exists() for p in mine)


def test_a_saved_path_with_parent_parts_does_not_break_another_run(record, tmp_path):  # noqa: F811
    transcript = record(A)[2]
    record(B)
    store = tmp_path / "app" / ".." / "codex"
    session_recorder(B, "agent", "codex", None, None, options={"codex_home": str(store)})(str(uuid.uuid4()))
    session = context.session_manager.get_run(B)["sdk_session"]
    assert session["store"] == str(tmp_path / "codex")
    context.session_manager.update_run(B, sdk_session={**session, "store": str(store)})
    purge(A, "--yes")
    assert not transcript.exists() and context.session_manager.get_run(B)["sdk_session"]["id"]
    assert str(tmp_path / "codex") in str(purge(B, "--yes", "--json")["conversation_copies"])


def test_a_released_history_with_docs_and_no_saved_store(record, project):  # noqa: F811
    har, messages, transcript = record(A, project, client=False, history=False)
    docs = write(project / "docs" / A / "README.md")
    entry = {
        "run_id": A, "mode": "manual", "output_mode": "docs", "prompt": "jobs",
        "paths": {"har_dir": str(har), "script_path": str(docs)},
        "sdk_session": {"id": transcript.stem, "sdk": "claude", "output_dir": str(project)},
    }
    path = context.session_manager.history_path
    path.write_text(json.dumps([entry]))
    age(project)
    purge(A, "--yes")
    assert not any(p.exists() for p in (har, messages, transcript)) and docs.exists()
    assert json.loads(path.read_text())[0]["paths"] == {"script_path": str(docs)}
    purge(A, "--clients", "--yes")
    assert not docs.parent.exists() and json.loads(path.read_text()) == []


def test_a_batch_that_never_registered_a_run_is_only_known_at_home(app_dir, project):
    own, foreign = (write(root / "batch" / BATCH / "results.jsonl", '{"status":"error"}') for root in (app_dir / "runs", project))
    age(own.parent), age(project)
    assert purge("--all", "--yes", "--json", "-o", str(project))["kept"] == [str(foreign.parent)]
    assert purge("--all", "--yes", "--json")["other_files"] == [str(own.parent)]
    assert foreign.exists() and not own.parent.exists()


@pytest.mark.skipif(os.name == "nt", reason="links need a right on Windows")
def test_a_linked_batch_parent_keeps_the_history(record, project):  # noqa: F811
    har = record(A, project)[0]
    result = write(project / "batch" / BATCH / "results.jsonl")
    context.session_manager.update_run(A, paths={"batch_dir": str(result.parent)})
    moved = result.parents[1].rename(project / "elsewhere")
    result.parents[1].symlink_to(moved, target_is_directory=True)
    said = purge("--all", "--clients", "--yes", "--json", code=1)
    assert str(result.parents[1]) in str(said["not_removed"]) and context.session_manager.get_run(A) and har.exists() and result.exists()
