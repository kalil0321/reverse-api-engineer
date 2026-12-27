"""`rae purge` in the folders of the user: only what is shown to be rae's goes, and only from where it was asked."""

import json
import os
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from reverse_api.checks.health import shape_of
from reverse_api.cli import main
from reverse_api.cli import purge as command
from reverse_api.runs import context
from tests.test_purge_command import A, B, C, age, claude, purge, record, write  # noqa: F401

LATER = f"{A}-1766600000-0a1b2c"


@pytest.fixture
def project(tmp_path):
    return tmp_path / "project"


RECORDED = '{"log": {"creator": {"name": "reverse-api-engineer"}}}'
SAID = '{"timestamp": "2026-01-02T03:04:05", "type": "prompt", "content": "the jobs"}\n'


def test_neither_a_name_nor_what_is_inside_proves_anything(project):
    mine = [
        write(project / "har" / A / "recording.har", RECORDED),
        write(project / "messages" / f"{A}.jsonl", SAID),
        write(project / "messages" / f"{B}.jsonl", '{"timestamp": 1, "content": 1, "type": ["a"]}\n'),
        *(write(project / kind / A / "a") for kind in ("docs", "scripts")),
        write(project / "checks" / "demo" / "0123456789abcdef.json.42.tmp"),
        write(project / "checks" / A / "0123456789abcdef.json", '{"at": "x", "shape": {}}'),
        write(project / f"tmp-{A}-01234567" / "a"),
        write(project / "batch" / "20261213-002211-abcdef" / "results.jsonl", ""),
        write(project / "batch" / "20261213-002211-abcdef" / "0001.json"),
    ]
    age(project)
    said = purge("--all", "--clients", "--yes", "--json", "-o", str(project))
    assert (said["runs"], said["other_files"], said["bytes"]) == ([], [], 0) and all(path.exists() for path in mine)
    assert {str(project / "har" / A), str(project / "docs" / A), str(project / "batch" / "20261213-002211-abcdef")} <= set(said["kept"])
    assert "the history does not say it is all rae's" in purge("--all", "--dry-run", "-o", str(project))


def test_a_folder_named_in_the_history_proves_nothing_of_the_clients_in_it(project):
    mine = [write(project / kind / "demo" / "a") for kind in ("scripts", "docs", "checks", "har")]
    age(project)
    context.session_manager.add_run("demo", "")
    context.session_manager.update_run("demo", sdk_session={"id": str(uuid.uuid4()), "output_dir": str(project)})
    said = purge("--all", "--clients", "--yes", "--json")
    assert all(path.exists() for path in mine) and len(said["kept"]) == 4


def test_what_the_history_names_there_goes_with_what_is_next_to_it(record, project):  # noqa: F811
    files = record(A, project)
    check = json.dumps({"at": "2026-01-02T03:04:05", "shape": shape_of([])})
    checked = write(project / "checks" / A / "0123456789abcdef.json", check).parent
    later = write(project / "har" / LATER / "recording.har", RECORDED).parent
    work = write(project / f"tmp-{A}-01234567" / "report.json", json.dumps({"run_id": A, "outcome": "ok"})).parent
    for path in (checked, later, work):
        age(path)
    said = purge("--all", "--clients", "--yes", "--json", "-o", str(project))
    assert (said["runs"], said["folders"], said["kept"]) == ([A], [str(project.resolve())], [])
    assert not any(path.exists() for path in [*files, checked, later, work])


def test_the_folder_asked_for_is_the_only_one(record, project, tmp_path, app_dir):  # noqa: F811
    other = tmp_path / "other"
    here, there, home = record(A, project), record(B, other), record(C)
    twin = write(app_dir / "runs" / "har" / A / "recording.har").parent
    vault = write(app_dir / "vaults" / uuid.uuid4().hex / "values.jsonl").parent
    age(twin), age(vault)
    said = purge("--all", "--clients", "--yes", "--json", "-o", str(project))
    assert (said["runs"], said["folders"]) == ([A], [str(project.resolve())])
    assert not any(path.exists() for path in here) and all(path.exists() for path in [*there, *home, twin, vault])
    assert {run["run_id"] for run in context.session_manager.history} == {B, C}


def test_a_run_in_two_folders_shows_both_and_keeps_its_line_until_both_are_done(record, project, tmp_path):  # noqa: F811
    record(A)
    client = write(project / "scripts" / A / "api_client.py").parent
    age(client)
    context.session_manager.update_run(A, paths={"script_path": str(client / "api_client.py")})
    look = purge(A, "--clients", "--dry-run", "--json")
    assert len(look["folders"]) == 2 and str(project.resolve()) in purge(A, "--clients", "--dry-run")
    assert purge(A, "--clients", "--yes", "--json", "-o", str(project))["runs"] == [A]
    assert not client.exists() and context.session_manager.get_run(A)["sdk_session"]["id"]


def test_a_run_of_its_own_is_no_reopened_one(record, app_dir):  # noqa: F811
    record(A)
    own = record(LATER)
    assert purge(A, "--yes", "--json")["runs"] == [A]
    assert all(path.exists() for path in own)


def test_a_run_that_waits_for_its_user_is_left_alone(record, app_dir):  # noqa: F811
    files = record(A, days=0.3)
    age(write(app_dir / "runs" / f"tmp-{A}-01234567" / "a").parent, 0.3)
    assert purge("--all", "--yes", "--json")["still_running"] == [A] and files[0].exists()


@contextmanager
def at_the_prompt(meanwhile):
    """A person at the terminal who says yes, after something else happened."""

    def confirm(*args, **kwargs):
        meanwhile()
        return True

    screen = SimpleNamespace(isatty=lambda: True)
    terminal = SimpleNamespace(stdin=screen, stdout=screen, exit=exit_with)
    with patch.object(command.click, "confirm", confirm), patch.object(command, "sys", terminal):
        yield


def exit_with(code):
    raise SystemExit(code)


def test_a_run_reopened_during_the_question_is_left_alone(record, app_dir):  # noqa: F811
    reopened, other = record(A), record(B)
    with at_the_prompt(lambda: write(app_dir / "runs" / f"tmp-{A}-01234567" / "a")):
        assert f"changed meanwhile: {A}" in purge("--all")
    assert all(path.exists() for path in reopened) and not other[0].exists()
    assert context.session_manager.get_run(A)["sdk_session"]["id"]


@pytest.fixture
def chrome(app_dir):
    return write(app_dir / "chrome" / "Default" / "Cookies").parent.parent


def test_the_sign_ins_go_and_a_capture_finds_the_lock_held(chrome, app_dir):
    from reverse_api.runs.purge import held_chrome

    held = []
    real = command.remove

    def remove(paths):
        with held_chrome() as free:
            held.append(not free)
        return real(paths)

    with patch.object(command, "remove", remove):
        said = purge("--sign-ins", "--yes", "--json")
    assert held == [True] and said["sign_ins"] and said["bytes"] == 1 and not (chrome / "Default").exists()
    assert purge("--sign-ins", "--yes", "--json")["other_files"] == []


def test_a_chrome_opened_before_or_during_the_question_keeps_its_sign_ins(chrome):
    from reverse_api.system.processes import try_lock

    with open(chrome / "rae.lock", "a+b") as handle:
        with at_the_prompt(lambda: try_lock(handle)):
            assert "has rae's Chrome open" in purge("--sign-ins", code=2)
        assert purge("--sign-ins", "--yes", "--json", code=2)["error_kind"] == "misuse"
    assert (chrome / "Default" / "Cookies").exists()


def test_a_windows_junction_is_a_link(tmp_path):
    from reverse_api.runs.ownership import is_link

    folder = write(tmp_path / "docs" / "a").parent
    assert not is_link(folder)
    found = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x410)  # what lstat says of one, on any Python
    with patch.object(Path, "lstat", lambda self: found):
        assert is_link(folder)


def test_the_json_names_all_that_goes_and_agrees_with_the_exit_code(record, app_dir):  # noqa: F811
    batch = write(app_dir / "runs" / "batch" / "20261213-002211-abcdef" / "0000.log", "12345").parent
    age(batch)
    look = purge("--all", "--dry-run", "--json")
    assert (look["runs"], look["other_files"], look["bytes"]) == ([], [str(batch)], 5)
    done = purge("--all", "--yes", "--json")
    assert (done["other_files"], done["bytes"], done["status"]) == ([str(batch)], 5, "ok")
    record(A, days=0)
    named = purge(A, "--yes", "--json", code=1)
    assert (named["status"], named["still_running"]) == ("error", [A]) and A in named["error"]
    assert purge("--all", "--yes", "--json")["status"] == "ok"


def test_the_help_promises_no_more_than_is_done():
    text = " ".join(CliRunner().invoke(main, ["purge", "--help"]).output.split())
    assert "may be gone in part" in text and "Copies synced into your projects stay" in text
    assert "Only the runs of this folder" in text


@pytest.mark.parametrize("empty", ["", "  "])
def test_an_empty_output_folder_is_a_mistake(record, project, empty):  # noqa: F811
    files = [*record(A), *record(B, project)]
    assert "is empty" in purge("--all", "--clients", "--yes", "--json", "-o", empty, code=2)["error"]
    assert all(path.exists() for path in files)


def test_a_conversation_shared_with_a_run_of_another_folder_stays(record, project, tmp_path):  # noqa: F811
    session = str(uuid.uuid4())
    transcript = record(A, project, session=session)[2]
    record(B, tmp_path / "other", session=session)
    look = purge("--all", "--dry-run", "--json", "-o", str(project))
    done = purge("--all", "--yes", "--json", "-o", str(project))
    assert done["runs"] == [A] and transcript.exists() and look["bytes"] == done["bytes"]
    purge(B, "--yes")
    assert not transcript.exists()


def test_a_client_edited_during_the_question_is_not_old(record):  # noqa: F811
    client, other = record(A)[3], record(B)[3]
    with at_the_prompt(lambda: write(client / "api_client.py", "print([2])")):
        assert f"changed meanwhile: {A}" in purge("--older-than", "30", "--clients")
    assert client.exists() and context.session_manager.get_run(A) and not other.exists()


def test_a_batch_that_goes_on_during_the_question_is_not_old(app_dir):
    batch = write(app_dir / "runs" / "batch" / "20261213-002211-abcdef" / "0000.log").parent
    age(batch)
    with at_the_prompt(lambda: write(batch / "0001.log")):
        purge("--older-than", "30")
    assert batch.exists()


@pytest.mark.skipif(os.name == "nt", reason="links need a right on Windows")
def test_a_default_folder_that_is_a_link_is_a_folder_of_the_user(record, project, app_dir):  # noqa: F811
    mine = [write(project / "docs" / "demo" / "a"), write(project / "scripts" / "build" / "a"), write(project / "har" / "old" / "a")]
    (app_dir / "runs").symlink_to(project, target_is_directory=True)
    files = record(A)
    age(project)
    assert purge("--all", "--clients", "--yes", "--json")["runs"] == [A]
    assert all(path.exists() for path in mine) and not any(path.exists() for path in files)


def test_what_stayed_is_not_counted_as_freed(record):  # noqa: F811
    from reverse_api.runs import purge as removal

    har = record(A)[0]
    real = removal._rmtree
    with patch.object(removal, "_rmtree", lambda path: [f"{path}: in use"] if path == har else real(path)):
        said = purge(A, "--yes", "--json", code=1)
    full = purge(A, "--yes", "--json")
    assert said["runs"] == [] and said["bytes"] > 0 and full["bytes"] == len("x")


def test_the_whole_profile_is_said_to_go(chrome):
    for text in (purge("--sign-ins", "--dry-run"), CliRunner().invoke(main, ["purge", "--help"]).output):
        said = " ".join(text.split())
        assert "whole saved profile" in said and "history" in said and "bookmarks" in said
