"""Choosing a run's script and preparing the shared venv, the same for `rae run` and `rae run --json`."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from reverse_api.runs import context
from reverse_api.runs.scripts import ScriptChoiceError, SharedVenv, _find_uv, _pip_config_files, choose_script
from reverse_api.system.node import trusted_which
from tests.fake_venv import failed_client, ready_venv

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
    monkeypatch.setattr("reverse_api.runs.scripts.sys.platform", platform)
    asked: list[str | None] = []
    monkeypatch.setattr("reverse_api.paths.get_base_output_dir", lambda output_dir: asked.append(output_dir) or tmp_path)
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
        patch("reverse_api.runs.scripts._find_uv", return_value=None),
        patch("subprocess.run", side_effect=run),
        pytest.raises(TimeoutError, match="venv: pip install timed out after 300 seconds"),
    ):
        venv.create(capture=capture)
    assert not venv.dir.exists()  # the next run starts over instead of using a venv without requests
    (pip_cmd, pip_kwargs) = calls[1]
    quiet = ["-q"] if capture else []
    assert pip_cmd == [str(venv.pip), "install", *quiet, "requests"]
    assert (pip_kwargs["timeout"], pip_kwargs["capture_output"]) == (300, capture)


@pytest.fixture
def uv(monkeypatch):
    """uv on PATH, and no pip setting it would ignore."""
    monkeypatch.setattr("reverse_api.runs.scripts._find_uv", lambda: "/opt/uv/bin/uv")
    _without_pip_settings(monkeypatch)
    return "/opt/uv/bin/uv"


def _without_pip_settings(monkeypatch):
    monkeypatch.setattr("reverse_api.runs.scripts._pip_config_files", lambda venv_dir: [])
    for name in [name for name in os.environ if name.upper().startswith("PIP_")]:
        monkeypatch.delenv(name)


def _create_commands(venv: SharedVenv) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    with patch("subprocess.run", side_effect=run):
        venv.create()
    return calls


def test_a_venv_uses_uv_when_it_is_available(tmp_path, uv):
    venv = SharedVenv(tmp_path / ".venv")

    # --seed keeps pip in the venv for a run without uv; --no-config keeps the working directory's uv settings out.
    assert _create_commands(venv) == [
        [uv, "--no-config", "venv", "--seed", "--python", sys.executable, str(venv.dir)],
        [uv, "--no-config", "pip", "install", "--python", str(venv.python), "-q", "requests"],
    ]


@pytest.mark.parametrize("name", ["PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL", "PIP_CONFIG_FILE", "PIP_REQUIRE_HASHES", "PIP_CONSTRAINT"])
def test_a_pip_setting_in_the_environment_keeps_pip(tmp_path, uv, monkeypatch, name):
    monkeypatch.setenv(name, "1")  # uv ignores them all: a hash policy or constraints, for one
    venv = SharedVenv(tmp_path / ".venv")

    assert _create_commands(venv) == [[sys.executable, "-m", "venv", str(venv.dir)], [str(venv.pip), "install", "-q", "requests"]]


@pytest.mark.parametrize(
    "variable,location",
    [
        ("HOME", ".config/pip/pip.conf"),
        ("HOME", ".pip/pip.conf"),
        ("HOME", "Library/Application Support/pip/pip.conf"),
        ("XDG_CONFIG_HOME", "pip/pip.conf"),
        ("XDG_CONFIG_DIRS", "pip/pip.conf"),
        ("APPDATA", "pip/pip.ini"),
        ("PROGRAMDATA", "pip/pip.ini"),
    ],
)
def test_a_pip_config_file_keeps_pip(tmp_path, uv, monkeypatch, variable, location):
    root = tmp_path / "root"
    for name in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "XDG_CONFIG_DIRS", "APPDATA", "PROGRAMDATA"):
        monkeypatch.setenv(name, str(tmp_path / "empty"))
    monkeypatch.setenv(variable, str(root))
    if variable == "HOME":
        monkeypatch.setenv("USERPROFILE", str(root))
    (root / location).parent.mkdir(parents=True)
    (root / location).write_text("[global]\nindex-url = https://pypi.example/simple\n")
    monkeypatch.setattr("reverse_api.runs.scripts._pip_config_files", _pip_config_files)
    venv = SharedVenv(tmp_path / ".venv")

    assert _create_commands(venv)[0] == [sys.executable, "-m", "venv", str(venv.dir)]
    assert Path("/etc/pip.conf") in _pip_config_files(venv.dir)


@pytest.mark.parametrize("name", ["pip.conf", "pip.ini"])
def test_the_venvs_own_pip_config_keeps_pip(tmp_path, uv, monkeypatch, name):
    venv = SharedVenv(tmp_path / ".venv")
    venv.dir.mkdir()
    (venv.dir / name).write_text("[install]\nrequire-hashes = true\n")
    monkeypatch.setattr("reverse_api.runs.scripts._pip_config_files", _pip_config_files)
    calls: list[list[str]] = []

    with patch("subprocess.run", side_effect=lambda cmd, **kwargs: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0)):
        venv.install("httpx", step="dependency")

    assert calls == [[str(venv.pip), "install", "-q", "httpx"]]


def test_uv_is_found_only_in_absolute_path_directories_other_than_the_working_one(tmp_path, monkeypatch):
    name = "uv.exe" if os.name == "nt" else "uv"
    here, trusted = tmp_path / "here", tmp_path / "bin"
    for directory in (here, trusted):
        directory.mkdir()
        (directory / name).write_text("")
        (directory / name).chmod(0o755)
    monkeypatch.chdir(here)

    monkeypatch.setenv("PATH", os.pathsep.join([".", str(here)]))
    assert _find_uv() is None
    monkeypatch.setenv("PATH", os.pathsep.join([".", str(here), str(trusted)]))
    found = _find_uv()
    assert found is not None and Path(found) == trusted / name  # on Windows, with the extension as PATHEXT spells it


def test_uv_starts_through_the_windows_launcher_check(tmp_path, uv, monkeypatch):
    monkeypatch.setattr("reverse_api.system.processes.resolve_windows_command", lambda argv: ["C:/uv/uv.exe", *argv[1:]])
    venv = SharedVenv(tmp_path / ".venv")

    assert [cmd[0] for cmd in _create_commands(venv)] == ["C:/uv/uv.exe", "C:/uv/uv.exe"]


def test_a_uv_launcher_that_cannot_run_safely_leaves_the_install_to_pip(tmp_path, uv, monkeypatch):
    def refuse(argv):
        raise ValueError("Cannot safely pass shell metacharacters to a Windows batch launcher.")

    monkeypatch.setattr("reverse_api.system.processes.resolve_windows_command", refuse)
    venv = SharedVenv(tmp_path / ".venv")

    assert _create_commands(venv) == [[sys.executable, "-m", "venv", str(venv.dir)], [str(venv.pip), "install", "-q", "requests"]]


@pytest.mark.skipif(trusted_which("uv") is None, reason="uv is not on PATH")
@pytest.mark.skipif(sys.version_info < (3, 12), reason="below 3.12, uv also seeds setuptools and wheel, which only the network has")
def test_a_real_uv_venv_keeps_pip_for_a_run_without_uv(tmp_path, monkeypatch):
    import ensurepip

    wheels = Path(ensurepip.__file__).parent / "_bundled"
    if not any(wheels.glob("pip-*.whl")):
        pytest.skip("this Python bundles no pip wheel")
    # Seed from the pip wheel Python bundles, never from the network.
    for name, value in {
        "UV_OFFLINE": "1", "UV_NO_INDEX": "1", "UV_FIND_LINKS": str(wheels), "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
    }.items():
        monkeypatch.setenv(name, value)
    _without_pip_settings(monkeypatch)
    monkeypatch.setattr("reverse_api.runs.scripts._find_uv", _find_uv)
    # uv would refuse this project's settings; rae's venv never reads them.
    project = tmp_path / "project"
    project.mkdir()
    (project / "uv.toml").write_text("index-url = 42\n")
    monkeypatch.chdir(project)
    venv = SharedVenv(tmp_path / ".venv")

    with patch.object(SharedVenv, "install"):  # requests would come from the network
        venv.create()
    assert venv.pip.is_file()

    monkeypatch.setattr("reverse_api.runs.scripts._find_uv", lambda: None)
    venv.install("--no-index", "--find-links", str(wheels), "pip", step="dependency")


def test_a_venv_without_pip_gets_it_before_pip_installs(tmp_path):
    venv = SharedVenv(tmp_path / ".venv")
    venv.python.parent.mkdir(parents=True)
    venv.python.write_text("")
    calls: list[tuple[list[str], int]] = []

    with patch("subprocess.run", side_effect=lambda cmd, **kw: calls.append((cmd, kw["timeout"])) or subprocess.CompletedProcess(cmd, 0)):
        venv.install("httpx", step="dependency")

    assert calls == [([str(venv.python), "-m", "ensurepip", "--default-pip"], 300), ([str(venv.pip), "install", "-q", "httpx"], 300)]


def test_a_real_venv_without_pip_installs_with_pip_after_ensurepip(tmp_path, monkeypatch):
    import ensurepip

    wheels = Path(ensurepip.__file__).parent / "_bundled"
    if not any(wheels.glob("pip-*.whl")):
        pytest.skip("this Python bundles no pip wheel")
    venv = SharedVenv(tmp_path / ".venv")
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv.dir)], check=True)  # as uv makes one without --seed
    # A pip setting leaves the install to pip, even with uv on PATH; nothing reaches the index.
    monkeypatch.setattr("reverse_api.runs.scripts._find_uv", lambda: "/opt/uv/bin/uv")
    monkeypatch.setenv("PIP_INDEX_URL", "http://127.0.0.1:9/simple")
    monkeypatch.setenv("PIP_DISABLE_PIP_VERSION_CHECK", "1")

    venv.install("--no-index", "--find-links", str(wheels), "pip", step="dependency")

    assert venv.pip.is_file()


def test_a_venv_falls_back_to_pip_without_uv(tmp_path):
    venv = SharedVenv(tmp_path / ".venv")
    calls: list[list[str]] = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with patch("reverse_api.runs.scripts._find_uv", return_value=None), patch("subprocess.run", side_effect=run):
        venv.create()

    assert calls[0] == [sys.executable, "-m", "venv", str(venv.dir)]
    assert calls[1] == [str(venv.pip), "install", "-q", "requests"]


def test_a_venv_creation_failure_reports_installer_output(tmp_path):
    venv = SharedVenv(tmp_path / ".venv")

    def run(cmd, **kwargs):
        (venv.dir / "bin").mkdir(parents=True)  # what the failed creation leaves
        raise subprocess.CalledProcessError(1, cmd, output=b"", stderr=b"Error: No Python at the requested path\n")

    with patch("subprocess.run", side_effect=run), pytest.raises(RuntimeError) as failure:
        venv.create()
    assert str(failure.value) == "venv: python -m venv failed (exit 1):\nError: No Python at the requested path"
    assert not venv.dir.exists()


def _failing_install(venv: SharedVenv, error: BaseException) -> str:
    """The error of installing httpx into an existing venv when the installer raises ``error``."""

    def run(cmd, **kwargs):
        assert kwargs["timeout"] == 300 and "text" not in kwargs  # output arrives as bytes, whatever the locale
        raise error

    with patch("subprocess.run", side_effect=run), pytest.raises((RuntimeError, TimeoutError)) as failure:
        venv.install("httpx", step="dependency")
    return str(failure.value)


def test_a_failed_install_names_the_installer_that_ran(tmp_path, uv):
    venv = SharedVenv(tmp_path / ".venv")
    error = subprocess.CalledProcessError(2, [uv], output=b"", stderr=b"error: No solution found when resolving: `httpx`")

    assert _failing_install(venv, error) == "dependency: uv pip install failed (exit 2):\nerror: No solution found when resolving: `httpx`"
    assert _failing_install(venv, subprocess.TimeoutExpired([uv], 300)) == "dependency: uv pip install timed out after 300 seconds"


def test_a_failed_install_reports_its_output_decoded_and_without_url_credentials(tmp_path):
    venv = SharedVenv(tmp_path / ".venv")
    stdout = "Collecting café\n".encode()
    stderr = b"ERROR: HTTP error 404 while getting https://user:s3cret@pypi.example/simple/cafe/?token=abc123#frag\n"

    message = _failing_install(venv, subprocess.CalledProcessError(1, ["pip"], output=stdout, stderr=stderr))

    assert message == "dependency: pip install failed (exit 1):\nCollecting café\nERROR: HTTP error 404 while getting https://pypi.example/simple/cafe/"


def test_a_failed_install_reports_request_paths_without_their_query(tmp_path):
    venv = SharedVenv(tmp_path / ".venv")
    stderr = (
        b"WARNING: Retrying after connection broken by 'NewConnectionError()': /simple/httpx/?token=SECRET1\n"
        b"ERROR: Max retries exceeded with url: /private/demo.whl?token=SECRET2#part (Caused by NewConnectionError())\n"
    )

    message = _failing_install(venv, subprocess.CalledProcessError(1, ["pip"], output=b"", stderr=stderr))

    assert "SECRET" not in message and "#part" not in message
    assert "': /simple/httpx/\n" in message and "url: /private/demo.whl (Caused by" in message


def test_only_the_end_of_a_long_installer_output_is_reported(tmp_path):
    venv = SharedVenv(tmp_path / ".venv")
    stderr = ("x" * 5000 + "\nERROR: the reason").encode()

    message = _failing_install(venv, subprocess.CalledProcessError(1, ["pip"], output=None, stderr=stderr))

    assert message.endswith("\nERROR: the reason") and len(message) < 1300


def test_a_hung_uv_venv_times_out_and_is_removed(tmp_path, uv):
    venv = SharedVenv(tmp_path / ".venv")

    def run(cmd, **kwargs):
        venv.dir.mkdir()
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])  # seeding pip can wait on the index

    with patch("subprocess.run", side_effect=run), pytest.raises(TimeoutError, match="^venv: uv venv timed out after 300 seconds$"):
        venv.create()
    assert not venv.dir.exists()


def run_json(tmp_path, monkeypatch, args, *, run_client, requirements: str | None = None):
    """`rae run --json`/`--json-stream` on a run whose client the test runs, with pip faked."""
    import json

    from click.testing import CliRunner

    from reverse_api.cli import commands as cli
    from reverse_api.runs.session import SessionManager

    client = tmp_path / "scripts" / "run1" / "api_client.py"
    client.parent.mkdir(parents=True, exist_ok=True)
    client.write_text("import httpx\n")
    if requirements is not None:
        (client.parent / "requirements.txt").write_text(requirements)
    history = SessionManager(tmp_path / "history.json")
    history.add_run("run1", "the jobs api", paths={"script_path": str(client)})
    monkeypatch.setattr(context, "session_manager", history)
    monkeypatch.setattr(context.config_manager, "get", lambda key, default=None: str(tmp_path) if key == "output_dir" else default)
    monkeypatch.setattr("reverse_api.paths.get_base_output_dir", lambda output_dir: tmp_path)
    ready_venv(tmp_path / ".venv")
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


def test_a_run_installs_its_requirements_with_uv(tmp_path, monkeypatch, uv):
    calls: list[list[str]] = []

    def run_client(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"ok\n", b"")

    result, events = run_json(tmp_path, monkeypatch, ["--json"], run_client=run_client, requirements="httpx\n")

    assert events[-1]["status"] == "ok", result.output
    requirements = tmp_path / "scripts" / "run1" / "requirements.txt"
    python = SharedVenv(tmp_path / ".venv").python
    assert calls[0] == [uv, "--no-config", "pip", "install", "--python", str(python), "-q", "-r", str(requirements)]


def test_requirements_are_installed_on_every_run(tmp_path, monkeypatch):
    calls: list[list[str]] = []

    def run_client(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"ok\n", b"")

    for _ in range(2):
        result, events = run_json(tmp_path, monkeypatch, ["--json-stream"], run_client=run_client, requirements="httpx>=0.25\n")
        assert result.exit_code == 0, result.output
        assert [e["event"] for e in events][2:4] == ["requirements_install_started", "requirements_install_completed"]

    # A shared venv can have changed since: another run's requirements, an auto-install, the user.
    assert len([c for c in calls if "-r" in c]) == 2


def test_failed_requirements_install_reports_installer_output(tmp_path, monkeypatch):
    def run_client(cmd, **kwargs):
        if "-r" in cmd:
            raise subprocess.CalledProcessError(
                1, cmd, output=b"", stderr=b"ERROR: Could not find a version that satisfies the requirement httpx"
            )
        return subprocess.CompletedProcess(cmd, 0, b"ok\n", b"")

    result, events = run_json(tmp_path, monkeypatch, ["--json"], run_client=run_client, requirements="httpx\n")

    assert result.exit_code == 1
    assert events[-1]["status"] == "error"
    assert events[-1]["error"].startswith("requirements: pip install failed (exit 1)")
    assert "Could not find a version that satisfies the requirement httpx" in events[-1]["error"]


def test_a_failed_install_is_an_engine_failure_whatever_its_output_says(tmp_path, monkeypatch):
    def run_client(cmd, **kwargs):
        if "-r" in cmd:
            raise subprocess.CalledProcessError(1, cmd, output=b"", stderr=b"ERROR: No matching distribution found for dnspython")
        return subprocess.CompletedProcess(cmd, 0, b"ok\n", b"")

    result, events = run_json(tmp_path, monkeypatch, ["--json"], run_client=run_client, requirements="dnspython\n")

    assert result.exit_code == 1
    assert (events[-1]["status"], events[-1]["error_kind"]) == ("error", "engine_failure")  # "dns" in the output says nothing
    assert events[-1]["error"] == "requirements: pip install failed (exit 1):\nERROR: No matching distribution found for dnspython"


def test_failed_requirements_install_is_a_clean_terminal_error(tmp_path, monkeypatch):
    def run_client(cmd, **kwargs):
        if "-r" in cmd:
            assert not kwargs["capture_output"]  # pip writes to the terminal
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0, b"ok\n", b"")

    result, _ = run_json(tmp_path, monkeypatch, [], run_client=run_client, requirements="httpx\n")

    assert result.exit_code == 1
    venv = tmp_path / ".venv"
    assert f"Error: could not prepare the Python environment in {venv}: requirements: pip install failed (exit 1)\n" in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize("error,kind", [(FileNotFoundError, "config_invalid"), (PermissionError, "permission_denied")])
def test_an_installer_that_cannot_start_is_a_clean_json_error(tmp_path, monkeypatch, error, kind):
    def run_client(cmd, **kwargs):
        if "-r" in cmd:
            raise error(2, "cannot start", cmd[0])
        return subprocess.CompletedProcess(cmd, 0, b"ok\n", b"")

    result, events = run_json(tmp_path, monkeypatch, ["--json"], run_client=run_client, requirements="httpx\n")

    assert result.exit_code == 1
    pip = str(SharedVenv(tmp_path / ".venv").pip)
    assert (events[-1]["error_kind"], events[-1]["error"]) == (kind, f"requirements: could not start pip install: [Errno 2] cannot start: {pip!r}")


def test_an_installer_that_cannot_start_is_a_clean_terminal_error(tmp_path, monkeypatch):
    def run_client(cmd, **kwargs):
        if "-r" in cmd:
            raise FileNotFoundError(2, "No such file or directory", cmd[0])
        return subprocess.CompletedProcess(cmd, 0, b"ok\n", b"")

    result, _ = run_json(tmp_path, monkeypatch, [], run_client=run_client, requirements="httpx\n")

    assert result.exit_code == 1 and isinstance(result.exception, SystemExit), result.exception
    venv = tmp_path / ".venv"
    assert f"Error: could not prepare the Python environment in {venv}: requirements: could not start pip install: [Errno 2]" in result.output


def test_a_missing_file_is_a_misuse(tmp_path, monkeypatch):
    result, events = run_json(tmp_path, monkeypatch, ["--json", "--file", "nope.py"], run_client=lambda cmd, **kw: None)
    assert (events[-1]["status"], events[-1]["error_kind"]) == ("error", "misuse"), result.output


def test_a_client_runs_without_other_tools_credentials(monkeypatch):
    from reverse_api.runs.scripts import client_env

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
    from reverse_api.runs.scripts import client_env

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


def _install_tsx(folder: Path) -> None:
    (folder / "node_modules" / "tsx" / "dist").mkdir(parents=True)
    (folder / "node_modules" / "tsx" / "dist" / "cli.mjs").write_text("")


def _bin_folders(folder: Path) -> list[str]:
    return [str(parent / "node_modules" / ".bin") for parent in (folder, *folder.parents)]


def test_a_typescript_client_with_its_own_tsx_gets_the_path_npx_gives(tmp_path, monkeypatch):
    from reverse_api.runs.scripts import client_env

    folder = tmp_path.resolve() / "client"
    _install_tsx(folder)
    monkeypatch.setenv("PATH", os.pathsep.join(["first", "second"]))
    monkeypatch.chdir(tmp_path)

    expected = os.pathsep.join([*_bin_folders(folder), "first", "second"])
    assert client_env(folder / "api_client.ts")["PATH"] == expected
    assert client_env(Path("client/api_client.ts"))["PATH"] == expected  # a relative output_dir


def test_other_clients_keep_their_path(tmp_path):
    from reverse_api.runs.scripts import client_env

    _install_tsx(tmp_path / "with_tsx")
    for script in ("without_tsx/api_client.ts", "with_tsx/api_client.js", "with_tsx/api_client.py"):
        assert client_env(tmp_path / script) == client_env()


def test_a_typescript_client_without_a_path_keeps_the_default_one(tmp_path, monkeypatch):
    from reverse_api.runs.scripts import client_env

    folder = tmp_path.resolve()
    _install_tsx(folder)
    monkeypatch.delenv("PATH", raising=False)

    assert client_env(folder / "api_client.ts")["PATH"] == os.pathsep.join([*_bin_folders(folder), os.defpath])


@pytest.mark.parametrize(
    "args",
    [["run", "run1", "--no-interactive"], ["run", "run1", "--json"], ["check", "run1", "--json"]],
    ids=["run", "json", "check"],
)
def test_a_typescript_client_started_without_npx_can_find_its_programs_by_name(tmp_path, monkeypatch, args):
    from click.testing import CliRunner

    from reverse_api.cli import commands as cli
    from reverse_api.runs.session import SessionManager

    folder = tmp_path.resolve() / "scripts" / "run1"
    _install_tsx(folder)
    (folder / "api_client.ts").write_text("")
    history = SessionManager(tmp_path / "history.json")
    history.add_run("run1", "the jobs api", paths={"script_path": str(folder / "api_client.ts")})
    monkeypatch.setattr(context, "session_manager", history)
    monkeypatch.setattr(context.config_manager, "get", lambda key, default=None: str(tmp_path) if key == "output_dir" else default)
    monkeypatch.setattr("shutil.which", lambda name, *a, **kw: name)
    seen: list[str] = []

    def run_client(cmd, *_, **kwargs):
        seen.append(kwargs["env"]["PATH"])
        return subprocess.CompletedProcess(cmd, 0, b"[1]", b"")

    with patch("subprocess.run", side_effect=run_client), patch("reverse_api.system.processes.run_within", side_effect=run_client):
        result = CliRunner().invoke(cli.main, args)

    assert result.exit_code == 0, result.output
    assert len(seen) == 1 and seen[0].split(os.pathsep)[: len(_bin_folders(folder))] == _bin_folders(folder)


@pytest.mark.parametrize(
    ("module", "package"),
    [("jwt", "PyJWT"), ("Crypto.Cipher", "pycryptodome"), ("yaml", "PyYAML"), ("websocket", "websocket-client"), ("httpx", "httpx")]
    + [("fitz", "PyMuPDF"), ("serial", "pyserial"), ("socketio", "python-socketio")]
    + [("dns.resolver", "dnspython"), ("engineio", "python-engineio"), ("execjs", "PyExecJS"), ("grpc", "grpcio"), ("snappy", "python-snappy")],
)
@pytest.mark.parametrize("flags", [["--json-stream"], ["--no-interactive"]], ids=["json", "terminal"])
def test_auto_install_installs_the_package_that_provides_the_module(tmp_path, monkeypatch, flags, module, package):
    installs: list[str] = []

    def run_client(cmd, **kwargs):
        if "pip" in Path(cmd[0]).name:
            installs.append(cmd[-1])
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        if installs:
            return subprocess.CompletedProcess(cmd, 0, b"jobs\n", b"")
        stderr = f"ModuleNotFoundError: No module named '{module}'"
        return failed_client(stderr, kwargs) if "stderr" in kwargs else subprocess.CompletedProcess(cmd, 1, b"", stderr.encode())

    result, events = run_json(tmp_path, monkeypatch, [*flags, "--auto-install"], run_client=run_client)

    assert result.exit_code == 0, result.output
    assert installs == [package]
    if events:
        assert {e["package"] for e in events if e["event"].startswith("dependency_")} == {package}
    else:
        assert f"Installed {package}" in result.output


def test_a_missing_dependency_is_reported_by_its_package(tmp_path, monkeypatch):
    def run_client(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, b"", b"ModuleNotFoundError: No module named 'jwt'")

    result, events = run_json(tmp_path, monkeypatch, ["--json"], run_client=run_client)

    assert result.exit_code == 1
    assert events[-1]["error"] == "missing dependency: PyJWT"
