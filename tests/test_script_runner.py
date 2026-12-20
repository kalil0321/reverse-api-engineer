"""Choosing a run's script and preparing the shared venv, the same for `rae run` and `rae run --json`."""

from __future__ import annotations

import subprocess
import sys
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

    with (
        patch("reverse_api.script_runner._find_uv", return_value=None),
        patch("subprocess.run", side_effect=run),
        pytest.raises(TimeoutError, match="venv: pip install timed out after 300 seconds"),
    ):
        venv.create(capture=capture)
    assert not venv.dir.exists()  # the next run starts over instead of using a venv without requests
    (pip_cmd, pip_kwargs) = calls[1]
    quiet = ["-q"] if capture else []
    assert pip_cmd == [str(venv.pip), "install", *quiet, "requests"]
    assert (pip_kwargs["timeout"], pip_kwargs["capture_output"]) == (300, capture)


def test_a_venv_uses_uv_when_it_is_available(tmp_path):
    venv = SharedVenv(tmp_path / ".venv")
    calls: list[list[str]] = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with patch("reverse_api.script_runner._find_uv", return_value="/opt/uv/bin/uv"), patch("subprocess.run", side_effect=run):
        venv.create()

    assert calls[0] == ["/opt/uv/bin/uv", "venv", "--python", sys.executable, str(venv.dir)]
    assert calls[1] == ["/opt/uv/bin/uv", "pip", "install", "--python", str(venv.python), "-q", "requests"]


def test_a_venv_falls_back_to_pip_without_uv(tmp_path):
    venv = SharedVenv(tmp_path / ".venv")
    calls: list[list[str]] = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with patch("reverse_api.script_runner._find_uv", return_value=None), patch("subprocess.run", side_effect=run):
        venv.create()

    assert calls[0] == [sys.executable, "-m", "venv", str(venv.dir)]
    assert calls[1] == [str(venv.pip), "install", "-q", "requests"]


def test_a_venv_creation_failure_reports_installer_output(tmp_path):
    venv = SharedVenv(tmp_path / ".venv")

    def run(cmd, **kwargs):
        raise subprocess.CalledProcessError(1, cmd, output="", stderr="No Python at the requested path")

    with (
        patch("reverse_api.script_runner._find_uv", return_value=None),
        patch("subprocess.run", side_effect=run),
        pytest.raises(RuntimeError, match="could not create the shared venv"),
    ):
        venv.create()
    assert not venv.dir.exists()


def run_json(tmp_path, monkeypatch, args, *, run_client, requirements: str | None = None):
    """`rae run --json`/`--json-stream` on a run whose client the test runs, with pip faked."""
    import json

    from click.testing import CliRunner

    from reverse_api import cli
    from reverse_api.session import SessionManager

    client = tmp_path / "scripts" / "run1" / "api_client.py"
    client.parent.mkdir(parents=True, exist_ok=True)
    client.write_text("import httpx\n")
    if requirements is not None:
        (client.parent / "requirements.txt").write_text(requirements)
    history = SessionManager(tmp_path / "history.json")
    history.add_run("run1", "the jobs api", paths={"script_path": str(client)})
    monkeypatch.setattr(cli, "session_manager", history)
    monkeypatch.setattr(cli.config_manager, "get", lambda key, default=None: str(tmp_path) if key == "output_dir" else default)
    monkeypatch.setattr("reverse_api.utils.get_base_output_dir", lambda output_dir: tmp_path)
    (tmp_path / ".venv").mkdir(exist_ok=True)
    with patch("reverse_api.script_runner._find_uv", return_value=None), patch("subprocess.run", side_effect=run_client):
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


def test_unchanged_requirements_are_not_installed_again(tmp_path, monkeypatch):
    calls: list[list[str]] = []

    def run_client(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"ok\n", b"")

    run_json(tmp_path, monkeypatch, ["--json-stream"], run_client=run_client, requirements="httpx>=0.25\n")
    _, events = run_json(tmp_path, monkeypatch, ["--json-stream"], run_client=run_client, requirements="httpx>=0.25\n")

    installs = [c for c in calls if "-r" in c]
    assert len(installs) == 1
    assert [e["event"] for e in events][:3] == ["run_resolved", "script_selected", "requirements_install_skipped"]


def test_changed_requirements_are_installed_again(tmp_path, monkeypatch):
    calls: list[list[str]] = []

    def run_client(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"ok\n", b"")

    run_json(tmp_path, monkeypatch, ["--json"], run_client=run_client, requirements="httpx>=0.25\n")
    run_json(tmp_path, monkeypatch, ["--json"], run_client=run_client, requirements="httpx>=0.27\n")

    assert len([c for c in calls if "-r" in c]) == 2


def test_empty_requirements_are_skipped(tmp_path, monkeypatch):
    calls: list[list[str]] = []

    def run_client(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"ok\n", b"")

    _, events = run_json(tmp_path, monkeypatch, ["--json-stream"], run_client=run_client, requirements="\n  \n")

    assert not any("-r" in c for c in calls)
    assert "requirements_install_started" not in [e["event"] for e in events]


def test_failed_requirements_install_reports_installer_output(tmp_path, monkeypatch):
    def run_client(cmd, **kwargs):
        if "-r" in cmd:
            raise subprocess.CalledProcessError(
                1, cmd, output="", stderr="ERROR: Could not find a version that satisfies the requirement httpx"
            )
        return subprocess.CompletedProcess(cmd, 0, b"ok\n", b"")

    result, events = run_json(tmp_path, monkeypatch, ["--json"], run_client=run_client, requirements="httpx\n")

    assert result.exit_code == 1
    assert events[-1]["status"] == "error"
    assert events[-1]["error"].startswith("requirements: pip install failed (exit 1)")
    assert "Could not find a version that satisfies the requirement httpx" in events[-1]["error"]


def test_failed_requirements_install_is_a_clean_terminal_error(tmp_path, monkeypatch):
    def run_client(cmd, **kwargs):
        if "-r" in cmd:
            raise subprocess.CalledProcessError(1, cmd, output="", stderr="no network")
        return subprocess.CompletedProcess(cmd, 0, b"ok\n", b"")

    result, _ = run_json(tmp_path, monkeypatch, [], run_client=run_client, requirements="httpx\n")

    assert result.exit_code == 1
    assert "requirements: pip install failed (exit 1)" in result.output
    assert "no network" in result.output


def test_a_missing_file_is_a_misuse(tmp_path, monkeypatch):
    result, events = run_json(tmp_path, monkeypatch, ["--json", "--file", "nope.py"], run_client=lambda cmd, **kw: None)
    assert (events[-1]["status"], events[-1]["error_kind"]) == ("error", "misuse"), result.output


def test_a_client_runs_without_other_tools_credentials(monkeypatch):
    from reverse_api.script_runner import client_env

    for name, value in {
        "PATH": "/usr/bin", "HOME": "/home/me", "HTTPS_PROXY": "http://proxy:3128",
        "ANTHROPIC_API_KEY": "sk-ant", "OPENAI_API_KEY": "sk-oai", "GITHUB_TOKEN": "ghp", "AWS_SECRET_ACCESS_KEY": "aws",
        "CURSOR_API_KEY": "grok", "OPENCODE_SERVER_PASSWORD": "pw", "HNALGOLIA_API_KEY": "from-the-shell", "SOME_TOKEN": "t",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("RAE_RUN_PASS_ENV", raising=False)

    env = client_env()

    assert {"PATH", "HOME", "HTTPS_PROXY"} <= set(env)
    others = {
        "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "CURSOR_API_KEY", "OPENCODE_SERVER_PASSWORD", "SOME_TOKEN",
    }
    assert not (others | {"HNALGOLIA_API_KEY"}) & set(env)  # the client reads its own from the .env beside it
    assert env["PYTHONIOENCODING"] == "utf-8"


def test_only_the_user_can_let_a_credential_through(tmp_path, monkeypatch):
    from reverse_api.script_runner import client_env

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    monkeypatch.setenv("HNALGOLIA_API_KEY", "from-the-shell")
    monkeypatch.setenv("RAE_RUN_PASS_ENV", "HNALGOLIA_API_KEY")
    # A generated .env.example naming another tool's key grants nothing: the model wrote it.
    (tmp_path / ".env.example").write_text("ANTHROPIC_API_KEY=placeholder\n")

    env = client_env()

    assert env["HNALGOLIA_API_KEY"] == "from-the-shell" and "ANTHROPIC_API_KEY" not in env


def test_rae_run_hands_the_client_the_filtered_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")
    seen: list[dict] = []

    def run_client(cmd, **kwargs):
        seen.append(kwargs.get("env") or {})
        return subprocess.CompletedProcess(cmd, 0, b"ok\n", b"")

    result, events = run_json(tmp_path, monkeypatch, ["--json"], run_client=run_client)
    assert events[-1]["status"] == "ok", result.output
    assert seen and all("ANTHROPIC_API_KEY" not in env and "PATH" in env for env in seen)
