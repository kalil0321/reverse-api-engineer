"""Choosing a run's script and preparing the shared venv, the same for `rae run` and `rae run --json`."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from reverse_api.script_runner import ScriptChoiceError, SharedVenv, choose_script

SCRIPTS = [Path("/runs/scripts/r1/api_client.py"), Path("/runs/scripts/r1/api_client.ts")]


def test_the_named_script_wins():
    assert choose_script(SCRIPTS, "api_client.ts", "r1") == SCRIPTS[1]


def test_a_missing_name_lists_what_there_is():
    with pytest.raises(ScriptChoiceError, match=r"'nope.py' not found\. Available: api_client\.py, api_client\.ts"):
        choose_script(SCRIPTS, "nope.py", "r1")


def test_a_single_script_needs_no_name():
    assert choose_script(SCRIPTS[:1], None, "r1") == SCRIPTS[0]


def test_several_scripts_need_a_name_unless_the_caller_can_ask():
    assert choose_script(SCRIPTS, None, "r1", can_ask=True) is None
    with pytest.raises(ScriptChoiceError, match="multiple scripts found for run r1; pass --file <name>"):
        choose_script(SCRIPTS, None, "r1")


@pytest.mark.parametrize("platform,python,pip", [("darwin", "bin/python", "bin/pip"), ("win32", "Scripts/python.exe", "Scripts/pip.exe")])
def test_the_shared_venv_has_its_platforms_layout(tmp_path, monkeypatch, platform, python, pip):
    monkeypatch.setattr("reverse_api.script_runner.sys.platform", platform)
    asked: list[str | None] = []
    monkeypatch.setattr("reverse_api.utils.get_base_output_dir", lambda output_dir: asked.append(output_dir) or tmp_path)
    venv = SharedVenv.under("/custom/output")
    assert asked == ["/custom/output"] and venv.dir == tmp_path / ".venv"
    assert (venv.python, venv.pip) == (venv.dir / python, venv.dir / pip)


@pytest.mark.parametrize("capture", [True, False])
def test_a_venv_whose_setup_fails_is_removed(tmp_path, capture):
    venv = SharedVenv(tmp_path / ".venv")
    calls: list[tuple[list[str], dict]] = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if "venv" in cmd:
            venv.dir.mkdir()
            return subprocess.CompletedProcess(cmd, 0)
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    with patch("subprocess.run", side_effect=run), pytest.raises(TimeoutError, match="venv: pip install timed out after 300 seconds"):
        venv.create(capture=capture)
    assert not venv.dir.exists()  # the next run starts over instead of using a venv without requests
    (pip_cmd, pip_kwargs) = calls[1]
    assert pip_cmd == [str(venv.pip), "install", "-q", "requests"]
    assert (pip_kwargs["timeout"], pip_kwargs["capture_output"]) == (300, capture)


def run_json(tmp_path, monkeypatch, args, *, run_client):
    """`rae run --json`/`--json-stream` on a run whose client the test runs, with pip faked."""
    import json

    from click.testing import CliRunner

    from reverse_api import cli
    from reverse_api.session import SessionManager

    client = tmp_path / "scripts" / "run1" / "api_client.py"
    client.parent.mkdir(parents=True)
    client.write_text("import httpx\n")
    history = SessionManager(tmp_path / "history.json")
    history.add_run("run1", "the jobs api", paths={"script_path": str(client)})
    monkeypatch.setattr(cli, "session_manager", history)
    monkeypatch.setattr(cli.config_manager, "get", lambda key, default=None: str(tmp_path) if key == "output_dir" else default)
    monkeypatch.setattr("reverse_api.utils.get_base_output_dir", lambda output_dir: tmp_path)
    (tmp_path / ".venv").mkdir()
    with patch("subprocess.run", side_effect=run_client):
        result = CliRunner().invoke(cli.main, ["run", "run1", *args])
    return result, [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]


def test_auto_install_installs_the_missing_module_once_and_retries(tmp_path, monkeypatch):
    calls: list[list[str]] = []

    def run_client(cmd, **kwargs):
        calls.append(cmd)
        if "pip" in Path(cmd[0]).name:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if len([c for c in calls if "pip" not in Path(c[0]).name]) == 1:
            return subprocess.CompletedProcess(cmd, 1, b"", b"ModuleNotFoundError: No module named 'httpx'")
        return subprocess.CompletedProcess(cmd, 0, b"jobs\n", b"")

    result, events = run_json(tmp_path, monkeypatch, ["--json-stream", "--auto-install"], run_client=run_client)

    assert result.exit_code == 0, result.output
    kinds = [e["event"] for e in events]
    assert kinds[-1] == "result" and events[-1]["status"] == "ok" and events[-1]["returncode"] == 0
    assert kinds.count("dependency_install_started") == 1 and kinds.count("process_retried") == 1
    installs = [c for c in calls if "pip" in Path(c[0]).name]
    assert installs == [[str(SharedVenv(tmp_path / ".venv").pip), "install", "-q", "httpx"]]
    assert len(calls) - len(installs) == 2  # the client ran twice: before and after the install


def test_a_missing_file_is_a_misuse(tmp_path, monkeypatch):
    result, events = run_json(tmp_path, monkeypatch, ["--json", "--file", "nope.py"], run_client=lambda cmd, **kw: None)
    assert (events[-1]["status"], events[-1]["error_kind"]) == ("error", "misuse"), result.output
