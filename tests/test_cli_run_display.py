"""list, show and run on real histories: prompts with brackets, runs saved outside the default folder, failed installs."""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import click
import pytest
from click.testing import CliRunner

from reverse_api.cli import commands as cli
from reverse_api.cli import history as history_view
from reverse_api.cli import run as run_command
from reverse_api.cli import runs as cli_runs
from reverse_api.engines.claude.engineer import ClaudeEngineer
from reverse_api.engines.questions import OTHER_OPTION
from reverse_api.runs import context
from reverse_api.runs.session import SessionManager
from tests.fake_venv import failed_client, ready_venv

PROMPT = "get [/api/v1] for [slug]"


@pytest.fixture
def history(tmp_path, monkeypatch):
    sm = SessionManager(tmp_path / "history.json")
    monkeypatch.setattr(context, "session_manager", sm)
    config = MagicMock(get=lambda key, default=None: str(tmp_path / "default") if key == "output_dir" else default)
    monkeypatch.setattr(context, "config_manager", config)
    for module in (cli_runs, history_view, run_command):  # each prints through its own console
        monkeypatch.setattr(module.console, "_width", 300)
    return sm


def saved_run(base, run_id, folder="scripts", file="api_client.py"):
    (base / folder / run_id).mkdir(parents=True)
    (base / folder / run_id / file).write_text("")
    (base / "har" / run_id).mkdir(parents=True)
    (base / "har" / run_id / "recording.har").write_text('{"log": {"entries": [{}]}}')
    (base / "messages").mkdir()
    (base / "messages" / f"{run_id}.jsonl").write_text("")
    return {"har_dir": str(base / "har" / run_id), "script_path": str(base / folder / run_id / file)}


@pytest.mark.parametrize(("mode", "folder", "file"), [("client", "scripts", "api_client.py"), ("docs", "docs", "openapi.json")])
@pytest.mark.parametrize("recorded", [False, True], ids=["default-path", "recorded-path"])
def test_history_keeps_listing_when_a_run_folder_is_now_a_file(history, tmp_path, monkeypatch, mode, folder, file, recorded):
    monkeypatch.chdir(tmp_path)
    base = tmp_path / ("custom" if recorded else "default")
    run_dir = base / folder / "collision"
    run_dir.parent.mkdir(parents=True)
    run_dir.write_text("local file")
    paths = {"script_path": str(run_dir / file)} if recorded else {}

    history.add_run("healthy", "p", paths=saved_run(tmp_path / "healthy", "healthy"))
    history.add_run("collision", "p")
    history.update_run("collision", output_mode=mode, paths=paths)

    runner = CliRunner()
    listed = runner.invoke(cli.main, ["list", "--json"])
    assert listed.exit_code == 0, listed.exception
    by_id = {entry["run_id"]: entry for entry in json.loads(listed.output)}
    assert by_id["healthy"]["files"] == ["api_client.py"]
    assert by_id["collision"]["files"] == []
    assert by_id["collision"]["file_count"] == 0
    assert by_id["collision"]["local_path"] is None
    assert by_id["collision"]["script_dir"] == str(run_dir)

    shown = runner.invoke(cli.main, ["show", "collision", "--json"])
    assert shown.exit_code == 0, shown.exception
    details = json.loads(shown.output)
    assert details["status"] == "ok"
    assert details["script_dir_exists"] is False
    assert details["files"] == []
    assert details["file_count"] == 0
    assert runner.invoke(cli.main, ["list", "--full"]).exit_code == 0
    assert runner.invoke(cli.main, ["show", "collision"]).exit_code == 0
    assert run_dir.read_text() == "local file"


@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError])
def test_history_without_a_working_directory(history, tmp_path, error):
    history.add_run("run1", "p", paths=saved_run(tmp_path / "default", "run1"))
    runner = CliRunner()
    with patch.object(Path, "cwd", side_effect=error("unavailable working directory")):
        listed = runner.invoke(cli.main, ["list", "--json"])
        shown = runner.invoke(cli.main, ["show", "run1", "--json"])

    assert listed.exit_code == 0, listed.exception
    assert shown.exit_code == 0, shown.exception
    for entry in (json.loads(listed.stdout)[0], json.loads(shown.stdout)):
        assert entry["run_id"] == "run1"
        assert entry["files"] == ["api_client.py"]
        assert entry["local_path"] is None
    assert listed.stderr == shown.stderr == "warning: could not read local scripts because the working directory is unavailable\n"


@pytest.mark.skipif(os.name == "nt", reason="Windows does not allow removing a process's current directory")
def test_history_absolute_saved_paths_with_relative_output_and_deleted_cwd(history, tmp_path, monkeypatch):
    paths = saved_run(tmp_path / "saved", "run1")
    history.add_run("run1", "p", paths=paths)
    monkeypatch.setattr(context.config_manager, "get", lambda key, default=None: "relative-output" if key == "output_dir" else default)
    cwd = tmp_path / "gone"
    cwd.mkdir()
    before = Path.cwd()
    try:
        os.chdir(cwd)
        cwd.rmdir()
        listed = CliRunner().invoke(cli.main, ["list", "--json"])
        shown = CliRunner().invoke(cli.main, ["show", "run1", "--json"])
        table = CliRunner().invoke(cli.main, ["list", "--full"])
        shown_table = CliRunner().invoke(cli.main, ["show", "run1"])
    finally:
        os.chdir(before)

    assert table.exit_code == shown_table.exit_code == 0
    assert listed.exit_code == 0, listed.exception
    assert shown.exit_code == 0, shown.exception
    for entry in (json.loads(listed.stdout)[0], json.loads(shown.stdout)):
        assert entry["run_id"] == "run1"
        assert entry["files"] == ["api_client.py"]
        assert entry["script_dir"] == str(Path(paths["script_path"]).parent)
        assert entry["local_path"] is None
    details = json.loads(shown.stdout)
    assert details["messages_path"] == str(tmp_path / "saved" / "messages" / "run1.jsonl")
    assert details["messages_path_exists"] is True
    assert details["har_dir"] == paths["har_dir"]
    assert details["har_dir_exists"] is True
    assert listed.stderr == shown.stderr == (
        "warning: could not resolve relative output folder because the working directory is unavailable\n"
        "warning: could not read local scripts because the working directory is unavailable\n"
    )


def test_history_relative_output_dir_with_working_directory(history, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(context.config_manager, "get", lambda key, default=None: "relative-output" if key == "output_dir" else default)
    saved_run(tmp_path / "relative-output", "run1")
    history.add_run("run1", "p")
    listed = CliRunner().invoke(cli.main, ["list", "--json"])
    shown = CliRunner().invoke(cli.main, ["show", "run1", "--json"])
    assert listed.exit_code == shown.exit_code == 0
    assert listed.stderr == shown.stderr == ""
    assert json.loads(listed.stdout)[0]["files"] == ["api_client.py"]
    assert json.loads(shown.stdout)["messages_path_exists"] is True


@pytest.mark.parametrize("failure", ["root", "late_root", "child"])
def test_history_keeps_readable_files_when_saved_folder_scan_fails(history, tmp_path, monkeypatch, failure):
    monkeypatch.chdir(tmp_path)
    healthy = saved_run(tmp_path / "healthy", "healthy")
    blocked = saved_run(tmp_path / "blocked", "blocked")
    # The saved artifact directory is not the optional local ./scripts copy.
    source = Path(blocked["script_path"]).parent
    readable = source / "api_client.py"
    denied = source / "document.txt"
    denied.write_text("synthetic")
    local = tmp_path / "scripts" / "copy"
    local.mkdir(parents=True)
    (local / readable.name).write_text("")
    (local / denied.name).write_text("synthetic")
    history.add_run("healthy", "p", paths=healthy)
    history.add_run("blocked", "p", paths=blocked)
    iterdir, is_file = Path.iterdir, Path.is_file

    def partial_root():
        yield readable
        raise OSError("interrupted saved folder enumeration")

    def scan(path):
        if path == source:
            if failure == "root":
                raise PermissionError(13, "Permission denied", str(path))
            if failure == "late_root":
                return partial_root()
        return iterdir(path)

    def check_file(path):
        if failure == "child" and path == denied:
            raise PermissionError(13, "Permission denied", str(path))
        return is_file(path)

    monkeypatch.setattr(Path, "iterdir", scan)
    monkeypatch.setattr(Path, "is_file", check_file)
    runner = CliRunner()
    listed = runner.invoke(cli.main, ["list", "--json"])
    shown = runner.invoke(cli.main, ["show", "blocked", "--json"])
    assert listed.exit_code == shown.exit_code == 0
    by_id = {entry["run_id"]: entry for entry in json.loads(listed.stdout)}
    assert by_id["healthy"]["files"] == ["api_client.py"]
    for entry in (by_id["blocked"], json.loads(shown.stdout)):
        assert entry["script_dir"] == str(source)
        assert entry["files"] == ([] if failure == "root" else ["api_client.py"])
        assert entry["file_count"] == len(entry["files"])
        assert entry["local_path"] is None
    assert listed.stderr == shown.stderr == f"warning: could not read all saved scripts in {source}\n"
    assert json.loads(shown.stdout)["script_dir_exists"] is True
    assert runner.invoke(cli.main, ["list", "--full"]).exit_code == 0
    assert runner.invoke(cli.main, ["show", "blocked"]).exit_code == 0
    assert denied.read_text() == "synthetic"


@pytest.mark.skipif(sys.platform == "win32" or not getattr(os, "geteuid", lambda: 0)(), reason="needs a folder its owner cannot read")
def test_history_lists_a_run_in_a_folder_it_may_not_enter(history, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    history.add_run("healthy", "p", paths=saved_run(tmp_path / "healthy", "healthy"))
    history.add_run("blocked", "p", paths=saved_run(tmp_path / "blocked", "blocked"))
    runner = CliRunner()
    (tmp_path / "blocked").chmod(0)
    try:
        listed = runner.invoke(cli.main, ["list", "--json"])
        shown = runner.invoke(cli.main, ["show", "blocked", "--json"])
    finally:
        (tmp_path / "blocked").chmod(0o700)
    assert {entry["run_id"]: entry["file_count"] for entry in json.loads(listed.stdout)} == {"healthy": 1, "blocked": 0}
    assert json.loads(shown.stdout)["har_dir_exists"] is False


@pytest.mark.parametrize("denied", ["root", "child", "late_root"])
def test_history_local_copy_access_failure_still_lists_runs(history, tmp_path, monkeypatch, denied):
    monkeypatch.chdir(tmp_path)
    paths = saved_run(tmp_path / "default", "run1")
    Path(paths["script_path"]).write_text("local copy")
    history.add_run("run1", "p", paths=paths)
    healthy = tmp_path / "scripts" / "healthy"
    healthy.mkdir(parents=True)
    (healthy / "api_client.py").write_text("local copy")
    blocked = tmp_path / "scripts" / "blocked"
    blocked.mkdir()
    (blocked / "other.py").write_text("other file")
    denied_dir = blocked if denied == "child" else blocked.parent
    real_iterdir = Path.iterdir

    def partial_root():
        yield healthy
        raise OSError("interrupted local scripts enumeration")

    def iterdir(path):
        if denied == "child" and path == blocked.parent:
            return iter((blocked, healthy))
        if denied == "late_root" and path == denied_dir:
            return partial_root()
        if path == denied_dir:
            raise PermissionError(13, "Permission denied", str(path))
        return real_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    runner = CliRunner()
    listed = runner.invoke(cli.main, ["list", "--json"])
    assert listed.exit_code == 0, listed.exception
    entry = json.loads(listed.stdout)[0]
    assert entry["run_id"] == "run1"
    assert entry["files"] == ["api_client.py"]
    assert entry["local_path"] == (None if denied == "root" else "./scripts/healthy/")
    assert listed.stderr == f"warning: could not read local scripts folder {denied_dir}\n"
    shown = runner.invoke(cli.main, ["show", "run1", "--json"])
    assert shown.exit_code == 0, shown.exception
    detail = json.loads(shown.stdout)
    assert detail["status"] == "ok"
    assert detail["files"] == entry["files"]
    assert detail["local_path"] == entry["local_path"]
    assert shown.stderr == listed.stderr
    assert (healthy / "api_client.py").read_text() == "local copy"
    assert (blocked / "other.py").read_text() == "other file"


def test_history_matches_the_contents_of_each_copy(history, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for run_id in ("one", "two", "three"):
        paths = saved_run(tmp_path / run_id, run_id)
        script = Path(paths["script_path"])
        script.write_text("print([])")
        (script.parent / "README.md").write_text(run_id)
        history.add_run(run_id, "jobs", paths=paths)
    for name in ("one", "two"):
        copy = tmp_path / "scripts" / name
        copy.mkdir(parents=True)
        (copy / "api_client.py").write_text("print([])")
        (copy / "README.md").write_text(name)

    runner = CliRunner()
    rows = json.loads(runner.invoke(cli.main, ["list", "--json"]).stdout)
    assert {r["run_id"]: r["local_path"] for r in rows} == {"one": "./scripts/one/", "two": "./scripts/two/", "three": None}
    (tmp_path / "scripts/one/api_client.py").write_text("print({})")
    assert json.loads(runner.invoke(cli.main, ["show", "one", "--json"]).stdout)["local_path"] is None


def test_history_honours_a_session_that_skipped_the_copy(history, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    history.add_run("run1", "jobs", paths=saved_run(tmp_path / "default", "run1"))
    history.update_run("run1", sdk_session={"id": "session", "local_copy": False})
    other = tmp_path / "scripts/other"
    other.mkdir(parents=True)
    (other / "api_client.py").write_text("")
    assert json.loads(CliRunner().invoke(cli.main, ["show", "run1", "--json"]).stdout)["local_path"] is None


def test_history_requires_one_matching_copy_including_nested_files(history, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    paths = saved_run(tmp_path / "default", "run1")
    history.add_run("run1", "jobs", paths=paths)
    source = Path(paths["script_path"]).parent
    (source / "scratch.tmp").write_text("ignored by sync")
    for folder in (source, tmp_path / "scripts/a", tmp_path / "scripts/b"):
        (folder / "lib").mkdir(parents=True)
        (folder / "lib/helper.py").write_text("one")
        (folder / "api_client.py").write_text("")

    def local_path():
        return json.loads(CliRunner().invoke(cli.main, ["show", "run1", "--json"]).stdout)["local_path"]

    assert local_path() is None
    (tmp_path / "scripts/a/lib/helper.py").write_text("two")
    assert local_path() == "./scripts/b/"
    (tmp_path / "scripts/b/lib/helper.py").write_text("two")
    assert local_path() is None


def test_history_does_not_count_the_output_folder_as_a_copy(history, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    history.add_run("run1", "jobs", paths=saved_run(tmp_path, "run1"))
    assert json.loads(CliRunner().invoke(cli.main, ["show", "run1", "--json"]).stdout)["local_path"] is None


@pytest.mark.parametrize("denied", ["source", "copy"])
def test_history_does_not_guess_when_a_file_cannot_be_read(history, tmp_path, monkeypatch, denied):
    monkeypatch.chdir(tmp_path)
    paths = saved_run(tmp_path / "default", "run1")
    history.add_run("run1", "jobs", paths=paths)
    copy = tmp_path / "scripts/other/api_client.py"
    copy.parent.mkdir(parents=True)
    copy.write_text("")
    blocked = copy if denied == "copy" else Path(paths["script_path"])
    original = Path.open

    def read(path, *args, **kwargs):
        if path == blocked:
            raise PermissionError
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", read)
    result = CliRunner().invoke(cli.main, ["list", "--json"])
    assert result.exit_code == 0 and json.loads(result.stdout)[0]["local_path"] is None
    assert "warning:" in result.stderr


@pytest.mark.parametrize("args", [["list"], ["list", "--full"], ["show"], ["run", "run1", "--ls"]])
def test_a_prompt_with_brackets_shows_as_typed(history, tmp_path, args):
    history.add_run("run1", PROMPT, timestamp="2026-01-01", paths=saved_run(tmp_path / "default", "run1"))
    result = CliRunner().invoke(cli.main, args)
    assert result.exit_code == 0, result.output
    assert PROMPT in result.output


@pytest.mark.parametrize("args", [["list"], ["list", "--full"], ["run", "run1", "--ls"]])
def test_names_and_prompts_show_literally(history, tmp_path, args):
    paths = saved_run(tmp_path / "[out]", "run1", file="get[slug].py")
    history.add_run("run1", ":rocket: jobs", timestamp="2026-01-01", paths=paths)
    result = CliRunner().invoke(cli.main, args)
    assert result.exit_code == 0, result.output
    assert ":rocket: jobs" in result.output
    shown = "get[slug].py" if "--ls" in args else str(Path(paths["script_path"]).parent)
    assert shown in result.output


# The second is how an old version saved a run that wrote a description of the API.
@pytest.mark.parametrize(("saved", "folder", "file"), [({}, "scripts", "api_client.py"), ({"output_mode": "docs"}, "docs", "openapi.json")])
def test_show_finds_a_run_saved_with_output_dir(history, tmp_path, saved, folder, file):
    history.add_run("run1", "p")
    history.update_run("run1", **saved, paths=saved_run(tmp_path / "custom", "run1", folder, file))
    shown = json.loads(CliRunner().invoke(cli.main, ["show", "run1", "--json"]).output)
    assert shown["files"] == [file] and shown["har_entries"] == 1
    assert shown["har_dir_exists"] and shown["messages_path_exists"] and shown["script_dir_exists"]


@pytest.mark.parametrize("paths", [{}, {"script_path": "/moved/docs/run1/openapi.json"}], ids=["no path", "moved"])
def test_the_files_of_an_old_run_that_described_an_api_are_found(history, tmp_path, paths):
    saved_run(tmp_path / "default", "run1", "docs", "openapi.json")
    history.add_run("run1", "p")
    history.update_run("run1", output_mode="docs", paths=paths)
    assert json.loads(CliRunner().invoke(cli.main, ["show", "run1", "--json"]).output)["files"] == ["openapi.json"]


def test_a_run_whose_folder_became_a_file_has_nothing_to_run(history, tmp_path):
    (tmp_path / "default/scripts").mkdir(parents=True)
    (tmp_path / "default/scripts/run1").write_text("the user's own")
    history.add_run("run1", "p")
    result = CliRunner().invoke(cli.main, ["run", "run1", "--ls"])
    assert result.exit_code == 1 and "No runnable scripts found for run run1" in " ".join(result.output.split())


PIP_FAILURES = [subprocess.CalledProcessError(1, ["pip"]), FileNotFoundError(2, "No such file or directory", "pip")]


@pytest.mark.parametrize("error", PIP_FAILURES, ids=["pip failed", "no pip"])
def test_a_failed_pip_install_is_a_clean_error(history, tmp_path, error):
    paths = saved_run(tmp_path / "default", "run1")
    (tmp_path / "default/scripts/run1/requirements.txt").write_text("nope")
    ready_venv(tmp_path / "default/.venv")
    history.add_run("run1", "p", paths=paths)
    with patch("subprocess.run", side_effect=error):
        result = CliRunner().invoke(cli.main, ["run", "run1", "--no-interactive"])
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit)
    assert "could not prepare the Python environment" in result.output


@pytest.mark.parametrize("error", PIP_FAILURES, ids=["pip failed", "no pip"])
def test_a_failed_dependency_install_is_a_clean_error(history, tmp_path, error):
    paths = saved_run(tmp_path / "default", "run1")
    ready_venv(tmp_path / "default/.venv")
    history.add_run("run1", "p", paths=paths)

    def run(cmd, **kwargs):
        if "install" in cmd:
            raise error
        return failed_client("ModuleNotFoundError: No module named 'httpx'\n", kwargs)

    with patch("subprocess.run", side_effect=run):
        result = CliRunner().invoke(cli.main, ["run", "run1", "--auto-install"])
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit)
    assert "could not install 'httpx'" in result.output


def picking(*positions, multi):
    """A questionary prompt that answers with the choices it offers at ``positions``."""

    def prompt(message, choices, **kwargs):
        values = [choices[i].value for i in positions]
        return MagicMock(ask_async=AsyncMock(return_value=values if multi else values[0]))

    return prompt


ALIKE = [{"label": "A - B", "description": "C"}, {"label": "A", "description": "B - C"}]  # both read "A - B - C"


@pytest.mark.parametrize("multi", [False, True])
@pytest.mark.parametrize(
    ("options", "position", "answer"),
    [
        ([{"label": "OAuth - PKCE", "description": "browser flow"}, {"label": "key"}], 0, "OAuth - PKCE"),
        (ALIKE, 0, "A - B"),
        (ALIKE, 1, "A"),
        ([{"label": OTHER_OPTION}], 0, OTHER_OPTION),  # an option, not the free answer
    ],
)
async def test_the_option_picked_is_answered_with_its_own_label(tmp_path, multi, options, position, answer):
    eng = ClaudeEngineer(run_id="run1", har_path=tmp_path / "x.har", prompt="p", output_dir=str(tmp_path))
    question = {"question": "auth?", "multiSelect": multi, "options": options}
    with (
        patch(f"questionary.{'checkbox' if multi else 'select'}", side_effect=picking(position, multi=multi)),
        patch("questionary.text") as free_answer,
    ):
        assert await eng._ask_user_questions([question]) == {"auth?": answer}
    free_answer.assert_not_called()


async def test_options_that_read_alike_can_both_be_picked(tmp_path):
    eng = ClaudeEngineer(run_id="run1", har_path=tmp_path / "x.har", prompt="p", output_dir=str(tmp_path))
    with patch("questionary.checkbox", side_effect=picking(0, 1, multi=True)):
        assert await eng._ask_user_questions([{"question": "auth?", "multiSelect": True, "options": ALIKE}]) == {"auth?": "A - B, A"}


@pytest.mark.parametrize("limit", ["0", "-1", "two", "1.5"])
def test_list_asks_for_a_positive_number_in_plain_words(history, tmp_path, limit):
    history.add_run("run1", "p", timestamp="2026-01-01", paths=saved_run(tmp_path / "default", "run1"))
    result = CliRunner().invoke(cli.main, ["list", "--limit", limit])
    assert result.exit_code == 2
    assert "please enter a positive number" in result.output
    assert "run1" not in result.output


def test_list_json_honours_limit(history, tmp_path):
    for run_id in ("run1", "run2"):
        history.add_run(run_id, "p", timestamp="2026-01-01", paths=saved_run(tmp_path / run_id, run_id))
    result = CliRunner().invoke(cli.main, ["list", "--json", "--limit", "1"])
    assert result.exit_code == 0, result.output
    assert len(json.loads(result.output)) == 1


@pytest.mark.parametrize("given", ["0", "17", "1.5", "abc"])
def test_a_number_of_parallel_runs_is_between_1_and_16(given):
    from reverse_api.cli.options import Count

    assert Count(16).convert("16", None, None) == 16
    with pytest.raises(click.BadParameter, match="from 1 to 16"):
        Count(16).convert(given, None, None)


@pytest.mark.parametrize(
    ("recording", "expected"),
    [
        ('{"log": {"entries": [{}, {}]}}', 2),
        ('{"log": {"entries": []}}', 0),
        ('{"log": {"entries": "two requests"}}', None),
        ('{"log": {"entries": {"first": {}, "second": {}}}}', None),
        ('{"log": {}}', None),
        ('{}', None),
        ('{"log": {"entries": null}}', None),
        ('{"log": null}', None),
        ('{"log":', None),
    ],
)
def test_show_reports_a_har_entry_count_only_for_an_entries_array(history, tmp_path, recording, expected):
    paths = saved_run(tmp_path / "default", "run1")
    (Path(paths["har_dir"]) / "recording.har").write_text(recording, encoding="utf-8")
    history.add_run("run1", "p", paths=paths)

    result = CliRunner().invoke(cli.main, ["show", "run1", "--json"])
    assert result.exit_code == 0, result.output
    details = json.loads(result.stdout)
    assert details["har_dir_exists"] is True
    assert details["har_entries"] == expected
    assert details["files"] == ["api_client.py"]
