"""Tests for the `run` command and its supporting functions (resolve_run, discover_scripts)."""

import io
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner

from reverse_api.runs.clients import discover_scripts, resolve_run
from reverse_api.runs.session import SessionManager
from tests.fake_venv import failed_client, ready_venv

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def session_with_runs(tmp_path):
    """SessionManager with pre-populated runs."""
    history_path = tmp_path / "history.json"
    sm = SessionManager(history_path)
    sm.add_run("abc123def456", "capture the ashby jobs api", mode="manual", paths={"script_path": "/scripts/abc123def456/api_client.py"})
    sm.add_run("def789ghi012", "go to hubspot and create an api", mode="agent", paths={"script_path": "/scripts/def789ghi012/api_client.py"})
    sm.add_run("111222333444", "browserbase mp4 recording api", mode="manual", paths={"script_path": "/scripts/111222333444/api_client.py"})
    return sm


@pytest.fixture
def empty_session(tmp_path):
    """SessionManager with no runs."""
    history_path = tmp_path / "history.json"
    return SessionManager(history_path)


@pytest.fixture
def scripts_dir(tmp_path):
    """Create a fake scripts directory with multiple .py files."""
    run_id = "abc123def456"
    d = tmp_path / "scripts" / run_id
    d.mkdir(parents=True)
    (d / "api_client.py").write_text("print('hello from api_client')")
    (d / "example_usage.py").write_text("print('hello from example')")
    (d / "README.md").write_text("# docs")
    (d / "requirements.txt").write_text("requests>=2.28")
    return d


@pytest.fixture
def scripts_dir_single(tmp_path):
    """Create a scripts directory with a single .py file."""
    run_id = "abc123def456"
    d = tmp_path / "scripts" / run_id
    d.mkdir(parents=True)
    (d / "api_client.py").write_text("print('only script')")
    return d


@pytest.fixture
def scripts_dir_empty(tmp_path):
    """Create a scripts directory with no .py files."""
    run_id = "abc123def456"
    d = tmp_path / "scripts" / run_id
    d.mkdir(parents=True)
    (d / "README.md").write_text("# no scripts here")
    return d


# ---------------------------------------------------------------------------
# resolve_run tests
# ---------------------------------------------------------------------------

class TestResolveRunExactId:
    """Test resolve_run with exact run_id matches."""

    def test_exact_match(self, session_with_runs):
        run = resolve_run("abc123def456", session_with_runs)
        assert run["run_id"] == "abc123def456"

    def test_exact_match_second_run(self, session_with_runs):
        run = resolve_run("def789ghi012", session_with_runs)
        assert run["run_id"] == "def789ghi012"

    def test_exact_match_third_run(self, session_with_runs):
        run = resolve_run("111222333444", session_with_runs)
        assert run["run_id"] == "111222333444"


class TestResolveRunFuzzyMatch:
    """Test resolve_run with fuzzy prompt/name matching."""

    def test_unique_prompt_match(self, session_with_runs):
        run = resolve_run("ashby", session_with_runs)
        assert run["run_id"] == "abc123def456"

    def test_no_match_raises(self, session_with_runs):
        with pytest.raises(click.ClickException, match="No run matching"):
            resolve_run("nonexistent_xyz", session_with_runs)

    def test_no_match_error_message_includes_identifier(self, session_with_runs):
        with pytest.raises(click.ClickException, match="zzzznotfound"):
            resolve_run("zzzznotfound", session_with_runs)

    def test_empty_history_raises(self, empty_session):
        with pytest.raises(click.ClickException, match="No run matching"):
            resolve_run("anything", empty_session)

    def test_case_insensitive_match(self, session_with_runs):
        run = resolve_run("ASHBY", session_with_runs)
        assert run["run_id"] == "abc123def456"

    def test_partial_run_id_match(self, session_with_runs):
        """Partial run_id substring should match via fuzzy search."""
        run = resolve_run("abc123", session_with_runs)
        assert run["run_id"] == "abc123def456"

    def test_multiple_matches_shows_picker(self, session_with_runs):
        """When multiple runs match, questionary picker is shown."""
        # "api" appears in all three prompts
        with patch("questionary.Choice", side_effect=lambda **kw: kw):
            with patch("questionary.select") as mock_select:
                mock_select.return_value.ask.return_value = session_with_runs.history[0]
                run = resolve_run("api", session_with_runs)
                mock_select.assert_called_once()
                assert run is not None

    def test_multiple_matches_user_cancels(self, session_with_runs):
        """When user cancels the picker, click.Abort is raised."""
        with patch("questionary.Choice", side_effect=lambda **kw: kw):
            with patch("questionary.select") as mock_select:
                mock_select.return_value.ask.return_value = None
                with pytest.raises(click.Abort):
                    resolve_run("api", session_with_runs)

    def test_matches_folder_name_from_paths(self, tmp_path):
        """Matches against folder name derived from paths.script_path."""
        history_path = tmp_path / "history.json"
        sm = SessionManager(history_path)
        sm.add_run("aaa111bbb222", "some generic prompt", paths={"script_path": "/scripts/aaa111bbb222/ashby_jobs_api/api_client.py"})
        # "ashby_jobs" should match the folder name in the path
        run = resolve_run("ashby_jobs", sm)
        assert run["run_id"] == "aaa111bbb222"

    def test_match_against_prompt_substring(self, tmp_path):
        """Matches substring within prompt text."""
        history_path = tmp_path / "history.json"
        sm = SessionManager(history_path)
        sm.add_run("xyz123", "go to stripe.com and reverse engineer the billing api")
        run = resolve_run("stripe", sm)
        assert run["run_id"] == "xyz123"

    def test_match_is_case_insensitive_on_prompt(self, tmp_path):
        """Case-insensitive matching on prompt content."""
        history_path = tmp_path / "history.json"
        sm = SessionManager(history_path)
        sm.add_run("xyz123", "Go to GitHub.com and capture API")
        run = resolve_run("github", sm)
        assert run["run_id"] == "xyz123"


# ---------------------------------------------------------------------------
# discover_scripts tests
# ---------------------------------------------------------------------------

class TestDiscoverScripts:
    """Test discover_scripts function."""

    def test_finds_py_files(self, scripts_dir, tmp_path):
        with patch("reverse_api.runs.clients.get_base_output_dir", return_value=tmp_path):
            scripts = discover_scripts("abc123def456")
        names = [s.name for s in scripts]
        assert "api_client.py" in names
        assert "example_usage.py" in names

    def test_excludes_non_py(self, scripts_dir, tmp_path):
        with patch("reverse_api.runs.clients.get_base_output_dir", return_value=tmp_path):
            scripts = discover_scripts("abc123def456")
        names = [s.name for s in scripts]
        assert "README.md" not in names
        assert "requirements.txt" not in names

    def test_excludes_init(self, scripts_dir, tmp_path):
        (scripts_dir / "__init__.py").write_text("")
        with patch("reverse_api.runs.clients.get_base_output_dir", return_value=tmp_path):
            scripts = discover_scripts("abc123def456")
        names = [s.name for s in scripts]
        assert "__init__.py" not in names

    def test_excludes_venv_files(self, scripts_dir, tmp_path):
        venv = scripts_dir / ".venv"
        venv.mkdir()
        (venv / "some_script.py").write_text("")
        with patch("reverse_api.runs.clients.get_base_output_dir", return_value=tmp_path):
            scripts = discover_scripts("abc123def456")
        for s in scripts:
            assert ".venv" not in str(s)

    def test_empty_dir_returns_empty(self, scripts_dir_empty, tmp_path):
        with patch("reverse_api.runs.clients.get_base_output_dir", return_value=tmp_path):
            scripts = discover_scripts("abc123def456")
        assert scripts == []

    def test_nonexistent_dir_returns_empty(self, tmp_path):
        with patch("reverse_api.runs.clients.get_base_output_dir", return_value=tmp_path):
            scripts = discover_scripts("doesnotexist999")
        assert scripts == []

    def test_sorted_by_name(self, scripts_dir, tmp_path):
        (scripts_dir / "zzz_last.py").write_text("")
        (scripts_dir / "aaa_first.py").write_text("")
        with patch("reverse_api.runs.clients.get_base_output_dir", return_value=tmp_path):
            scripts = discover_scripts("abc123def456")
        names = [s.name for s in scripts]
        assert names == sorted(names)

    def test_custom_output_dir(self, tmp_path):
        custom = tmp_path / "custom_out"
        d = custom / "scripts" / "run1"
        d.mkdir(parents=True)
        (d / "main.py").write_text("print('hi')")
        scripts = discover_scripts("run1", output_dir=str(custom))
        assert len(scripts) == 1
        assert scripts[0].name == "main.py"

    def test_single_script(self, scripts_dir_single, tmp_path):
        with patch("reverse_api.runs.clients.get_base_output_dir", return_value=tmp_path):
            scripts = discover_scripts("abc123def456")
        assert len(scripts) == 1
        assert scripts[0].name == "api_client.py"

    def test_pycache_dir_contents_excluded(self, scripts_dir, tmp_path):
        cache = scripts_dir / "__pycache__"
        cache.mkdir()
        (cache / "module.cpython-313.pyc").write_text("")
        with patch("reverse_api.runs.clients.get_base_output_dir", return_value=tmp_path):
            scripts = discover_scripts("abc123def456")
        for s in scripts:
            assert "__pycache__" not in str(s)

    def test_empty_run_id_raises(self):
        with pytest.raises(ValueError, match="cannot be empty"):
            discover_scripts("")

    def test_invalid_run_id_raises(self):
        with pytest.raises(ValueError, match="Invalid run_id"):
            discover_scripts("../../../etc")

    def test_trailing_newline_in_run_id_raises(self):
        with pytest.raises(ValueError, match="Invalid run_id"):
            discover_scripts("abc123def456\n")

    def test_too_long_run_id_raises(self):
        with pytest.raises(ValueError, match="too long"):
            discover_scripts("a" * 65)

    def test_finds_all_language_extensions(self, scripts_dir_empty, tmp_path):
        for name in [
            "api_client.py", "api_client.js", "api_client.ts", "api_client.go",
            "api_client.java", "api_client.cs", "api_client.php",
            "api_client.rb", "api_client.c", "api_client.psm1",
        ]:
            (scripts_dir_empty / name).write_text("")
        with patch("reverse_api.runs.clients.get_base_output_dir", return_value=tmp_path):
            scripts = discover_scripts("abc123def456")
        assert len(scripts) == 10

    def test_excludes_vendored_cjson(self, scripts_dir_empty, tmp_path):
        (scripts_dir_empty / "api_client.c").write_text("")
        (scripts_dir_empty / "cJSON.c").write_text("")
        (scripts_dir_empty / "cJSON.h").write_text("")
        with patch("reverse_api.runs.clients.get_base_output_dir", return_value=tmp_path):
            scripts = discover_scripts("abc123def456")
        assert [s.name for s in scripts] == ["api_client.c"]

    def test_excludes_build_dirs(self, scripts_dir_empty, tmp_path):
        (scripts_dir_empty / "api_client.cs").write_text("")
        for d in ["node_modules", "bin", "obj", "target"]:
            sub = scripts_dir_empty / d
            sub.mkdir()
            (sub / "generated.cs").write_text("")
        with patch("reverse_api.runs.clients.get_base_output_dir", return_value=tmp_path):
            scripts = discover_scripts("abc123def456")
        assert [s.name for s in scripts] == ["api_client.cs"]

    def test_output_dir_under_build_dir_name_still_discovers(self, tmp_path):
        """A custom output_dir whose *parent* path contains a build-dir name
        (e.g. /tmp/target/...) must not exclude the run's scripts."""
        out = tmp_path / "target" / "myout"
        d = out / "scripts" / "run1"
        d.mkdir(parents=True)
        (d / "api_client.go").write_text("")
        scripts = discover_scripts("run1", output_dir=str(out))
        assert [s.name for s in scripts] == ["api_client.go"]

    def test_excludes_non_script_support_files(self, scripts_dir_empty, tmp_path):
        (scripts_dir_empty / "api_client.java").write_text("")
        (scripts_dir_empty / "pom.xml").write_text("")
        (scripts_dir_empty / "go.mod").write_text("")
        (scripts_dir_empty / "ApiClient.csproj").write_text("")
        with patch("reverse_api.runs.clients.get_base_output_dir", return_value=tmp_path):
            scripts = discover_scripts("abc123def456")
        assert [s.name for s in scripts] == ["api_client.java"]


class TestDiscoverScriptsRunMetadata:
    """Test discover_scripts with run_metadata (stored path) fallback."""

    def test_uses_stored_path_from_metadata(self, tmp_path):
        """Prefers the stored script_path from run metadata over output_dir."""
        stored_dir = tmp_path / "old_output" / "scripts" / "run1"
        stored_dir.mkdir(parents=True)
        (stored_dir / "api_client.py").write_text("print('stored')")

        metadata = {"paths": {"script_path": str(stored_dir / "api_client.py")}}
        # output_dir points somewhere else entirely
        scripts = discover_scripts("run1", output_dir=str(tmp_path / "new_output"), run_metadata=metadata)
        assert len(scripts) == 1
        assert scripts[0].parent == stored_dir

    def test_falls_back_to_output_dir_when_stored_missing(self, tmp_path):
        """Falls back to output_dir when stored path doesn't exist."""
        fallback_dir = tmp_path / "scripts" / "run1"
        fallback_dir.mkdir(parents=True)
        (fallback_dir / "api_client.py").write_text("print('fallback')")

        metadata = {"paths": {"script_path": "/nonexistent/path/api_client.py"}}
        with patch("reverse_api.runs.clients.get_base_output_dir", return_value=tmp_path):
            scripts = discover_scripts("run1", run_metadata=metadata)
        assert len(scripts) == 1

    def test_falls_back_when_no_metadata(self, scripts_dir, tmp_path):
        """Works without run_metadata (backwards compatible)."""
        with patch("reverse_api.runs.clients.get_base_output_dir", return_value=tmp_path):
            scripts = discover_scripts("abc123def456", run_metadata=None)
        assert len(scripts) >= 1


# ---------------------------------------------------------------------------
# CLI `run` command integration tests (using Click's CliRunner)
# ---------------------------------------------------------------------------

@pytest.fixture
def cli_runner():
    return CliRunner()


@pytest.fixture
def mock_cli_env(tmp_path, session_with_runs):
    """Patch the module-level globals of cli/run.py for testing."""
    scripts_dir = tmp_path / "scripts" / "abc123def456"
    scripts_dir.mkdir(parents=True)
    (scripts_dir / "api_client.py").write_text("import sys; print('args:', sys.argv[1:])")
    (scripts_dir / "example_usage.py").write_text("print('example')")

    # Single-script run
    scripts_dir2 = tmp_path / "scripts" / "def789ghi012"
    scripts_dir2.mkdir(parents=True)
    (scripts_dir2 / "api_client.py").write_text("print('hubspot client')")

    # Empty run (no .py files)
    scripts_dir3 = tmp_path / "scripts" / "111222333444"
    scripts_dir3.mkdir(parents=True)

    patches = [
        patch("reverse_api.runs.context.session_manager", session_with_runs),
        patch("reverse_api.runs.context.config_manager", MagicMock(get=MagicMock(return_value=None))),
        patch("reverse_api.runs.clients.get_base_output_dir", return_value=tmp_path),
        patch("reverse_api.paths.get_base_output_dir", return_value=tmp_path),
    ]
    for p in patches:
        p.start()
    yield tmp_path, session_with_runs
    for p in patches:
        p.stop()


class TestRunCommandHelp:
    """Test --help and basic CLI parsing."""

    def test_help_output(self, cli_runner):
        from reverse_api.cli import main
        result = cli_runner.invoke(main, ["run", "--help"])
        assert result.exit_code == 0
        assert "IDENTIFIER" in result.output
        assert "--ls" in result.output
        assert "--file" in result.output

    def test_help_shows_examples(self, cli_runner):
        from reverse_api.cli import main
        result = cli_runner.invoke(main, ["run", "--help"])
        assert "reverse-api-engineer run" in result.output


class TestRunCommandLs:
    """Test --ls flag."""

    def test_ls_shows_scripts(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        result = cli_runner.invoke(main, ["run", "abc123def456", "--ls"])
        assert result.exit_code == 0
        assert "api_client.py" in result.output
        assert "example_usage.py" in result.output

    def test_ls_shows_file_sizes(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        result = cli_runner.invoke(main, ["run", "abc123def456", "--ls"])
        assert "Size" in result.output
        assert "Modified" in result.output
        assert "B" in result.output

    def test_ls_no_scripts_error(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        result = cli_runner.invoke(main, ["run", "111222333444", "--ls"])
        assert result.exit_code == 1
        assert "No runnable scripts" in result.output

    def test_ls_with_fuzzy_name(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        result = cli_runner.invoke(main, ["run", "ashby", "--ls"])
        assert result.exit_code == 0
        assert "api_client.py" in result.output

    def test_ls_does_not_execute(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        with patch("subprocess.run") as mock_sub:
            cli_runner.invoke(main, ["run", "abc123def456", "--ls"])
        mock_sub.assert_not_called()

    def test_ls_tolerates_a_script_that_vanishes_after_discovery(self, cli_runner, mock_cli_env, monkeypatch):
        from reverse_api.cli import main
        from reverse_api.cli import run as run_command

        tmp_path = mock_cli_env[0]
        script = tmp_path / "scripts" / "abc123def456" / "api_client.py"
        real_stat = Path.stat

        def stat(self, *args, **kwargs):
            if self == script:
                raise FileNotFoundError(self)
            return real_stat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", stat)
        with patch.object(run_command, "discover_scripts", return_value=[script]):
            result = cli_runner.invoke(main, ["run", "abc123def456", "--ls"])

        assert result.exit_code == 0, result.output
        assert "api_client.py" in result.output


def test_run_payload_keeps_a_vanished_script_without_stats(tmp_path, monkeypatch):
    from reverse_api.output.payload import _build_run_payload

    script = tmp_path / "api_client.py"
    script.write_text("print('hello')\n")
    real_stat = Path.stat

    def stat(self, *args, **kwargs):
        if self == script:
            raise FileNotFoundError(self)
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    payload = _build_run_payload(identifier="run1", scripts=[script])

    assert payload["scripts"] == [{"name": "api_client.py", "path": str(script), "size": None, "modified": None}]


class TestRunCommandFileFlag:
    """Test --file flag."""

    def test_file_flag_selects_script(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")) as mock_sub:
            cli_runner.invoke(main, ["run", "abc123def456", "--file", "example_usage.py"])
        assert mock_sub.called
        call_args = mock_sub.call_args[0][0]
        assert "example_usage.py" in str(call_args[1])

    def test_file_flag_nonexistent_file(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        result = cli_runner.invoke(main, ["run", "abc123def456", "--file", "nope.py"])
        assert result.exit_code != 0
        assert "nope.py" in result.output
        assert "Available" in result.output

    def test_file_flag_lists_available_on_error(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        result = cli_runner.invoke(main, ["run", "abc123def456", "--file", "missing.py"])
        assert "api_client.py" in result.output
        assert "example_usage.py" in result.output


class TestRunCommandExecution:
    """Test actual script execution."""

    def test_single_script_auto_selected(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")) as mock_sub:
            cli_runner.invoke(main, ["run", "def789ghi012"])
        assert mock_sub.called
        call_args = mock_sub.call_args[0][0]
        assert "api_client.py" in str(call_args[1])

    def test_python_script_runs_from_its_folder(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        tmp_path = mock_cli_env[0]
        script = tmp_path / "scripts" / "def789ghi012" / "api_client.py"
        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")) as mock_sub:
            cli_runner.invoke(main, ["run", "def789ghi012"])
        run_call = next(call for call in mock_sub.call_args_list if str(script) in call[0][0])
        assert run_call.kwargs["cwd"] == str(script.parent)

    def test_json_run_python_script_runs_from_its_folder(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        tmp_path = mock_cli_env[0]
        script = tmp_path / "scripts" / "def789ghi012" / "api_client.py"
        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")) as mock_sub:
            cli_runner.invoke(main, ["run", "def789ghi012", "--json"])
        run_call = next(call for call in mock_sub.call_args_list if str(script) in call[0][0])
        assert run_call.kwargs["cwd"] == str(script.parent)


    def test_json_run_reports_an_interrupt_as_a_result_event(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main

        def run(cmd, **kwargs):
            if "api_client.py" in str(cmd):
                raise KeyboardInterrupt
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("subprocess.run", side_effect=run):
            result = cli_runner.invoke(main, ["run", "def789ghi012", "--json-stream"])

        events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
        assert events[-1]["event"] == "result"
        assert events[-1]["status"] == "error"
        assert events[-1]["error"] == "interrupted"
        assert events[-1]["error_kind"] == "interrupted"
        assert result.exit_code == 1

    def test_args_passthrough(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")) as mock_sub:
            cli_runner.invoke(main, ["run", "def789ghi012", "--", "--org", "acme", "--limit", "10"])
        call_args = mock_sub.call_args[0][0]
        assert "--org" in call_args
        assert "acme" in call_args
        assert "--limit" in call_args
        assert "10" in call_args

    def test_exit_code_forwarded(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        with patch("subprocess.run", return_value=MagicMock(returncode=42, stdout="", stderr="err")):
            result = cli_runner.invoke(main, ["run", "def789ghi012"])
        assert result.exit_code == 42

    def test_exit_code_zero_on_success(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="ok", stderr="")):
            result = cli_runner.invoke(main, ["run", "def789ghi012"])
        assert result.exit_code == 0

    def test_multiple_scripts_shows_picker(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        tmp_path = mock_cli_env[0]
        script_path = tmp_path / "scripts" / "abc123def456" / "api_client.py"
        with patch("questionary.Choice", side_effect=lambda **kw: kw):
            with patch("questionary.select") as mock_select:
                mock_select.return_value.ask.return_value = script_path
                with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")):
                    cli_runner.invoke(main, ["run", "abc123def456"])
                mock_select.assert_called_once()

    def test_multiple_scripts_user_cancels_picker(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        with patch("questionary.Choice", side_effect=lambda **kw: kw):
            with patch("questionary.select") as mock_select:
                mock_select.return_value.ask.return_value = None
                result = cli_runner.invoke(main, ["run", "abc123def456"])
        assert result.exit_code != 0


class TestRunCommandNoScripts:
    """Test error handling when no scripts exist."""

    def test_no_scripts_shows_error(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        result = cli_runner.invoke(main, ["run", "111222333444"])
        assert result.exit_code == 1
        assert "No runnable scripts" in result.output

    def test_no_scripts_shows_prompt_preview(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        result = cli_runner.invoke(main, ["run", "111222333444"])
        assert "browserbase" in result.output

    def test_no_matching_run(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        result = cli_runner.invoke(main, ["run", "totallynonexistent"])
        assert result.exit_code != 0
        assert "No run matching" in result.output


class TestRunCommandSharedVenv:
    """Test shared venv and dependency management."""

    def test_creates_shared_venv_on_first_run(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        ok = MagicMock(returncode=0, stdout="", stderr="")
        with patch("subprocess.run", return_value=ok) as mock_sub:
            cli_runner.invoke(main, ["run", "def789ghi012"])

        # Should have: venv create, pip install requests, script run = 3 calls
        assert mock_sub.call_count == 3
        # First call: create venv
        assert "venv" in mock_sub.call_args_list[0][0][0]
        # Second call: pip install requests
        pip_args = mock_sub.call_args_list[1][0][0]
        assert "requests" in pip_args
        # Third call: script runs with venv python
        assert ".venv" in str(mock_sub.call_args_list[2][0][0][0])

    @pytest.mark.parametrize("step", ["venv", "requirements"])
    def test_pip_install_timeout(self, cli_runner, mock_cli_env, step):
        from reverse_api.cli import main
        tmp_path = mock_cli_env[0]
        venv_dirs = []

        def run(cmd, **kwargs):
            if "venv" in cmd:
                venv_dirs.append(Path(cmd[-1]))
                venv_dirs[0].mkdir(parents=True)
            elif "install" in cmd and ("-r" in cmd) == (step == "requirements"):
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return MagicMock(returncode=0, stdout="", stderr="")

        for script in tmp_path.rglob("*.py"):
            (script.parent / "requirements.txt").write_text("httpx\n")
        with patch("subprocess.run", side_effect=run):
            result = cli_runner.invoke(main, ["run", "def789ghi012", "--json"])

        payload = json.loads(result.stdout)
        assert payload["error_kind"] == "network"
        assert payload["error"] == f"{step}: pip install timed out after 300 seconds"
        # An incomplete venv isn't kept for the next run
        assert venv_dirs[0].exists() == (step == "requirements")

    @pytest.mark.parametrize("step", ["venv", "requirements", "dependency"])
    def test_pip_install_timeout_in_the_terminal(self, cli_runner, mock_cli_env, step):
        from reverse_api.cli import main
        tmp_path = mock_cli_env[0]
        venv_dirs = []

        def run(cmd, **kwargs):
            if "venv" in cmd:
                venv_dirs.append(Path(cmd[-1]))
                venv_dirs[0].mkdir(parents=True)
            elif "install" in cmd:
                kind = "requirements" if "-r" in cmd else "venv" if cmd[-1] == "requests" else "dependency"
                if kind == step:
                    raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))
            elif step == "dependency":
                return failed_client("ModuleNotFoundError: No module named 'httpx'", kwargs)
            return MagicMock(returncode=0, stdout="", stderr="")

        for script in tmp_path.rglob("*.py"):
            (script.parent / "requirements.txt").write_text("httpx\n")
        with patch("subprocess.run", side_effect=run):
            result = cli_runner.invoke(main, ["run", "def789ghi012", "--auto-install"])

        assert result.exit_code == 1
        assert f"{step}: pip install timed out after 300 seconds" in result.output
        # An incomplete venv isn't kept for the next run
        assert venv_dirs[0].exists() == (step != "venv")

    def test_skips_venv_creation_when_exists(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        tmp_path = mock_cli_env[0]
        # Pre-create shared venv
        venv = tmp_path / ".venv"
        ready_venv(venv)

        ok = MagicMock(returncode=0, stdout="", stderr="")
        with patch("subprocess.run", return_value=ok) as mock_sub:
            cli_runner.invoke(main, ["run", "def789ghi012"])

        # Only the script execution call — no venv create, no pip install
        assert mock_sub.call_count == 1

    def test_recreates_an_incomplete_shared_venv(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        tmp_path = mock_cli_env[0]
        venv = tmp_path / ".venv"
        (venv / "bin").mkdir(parents=True)  # creation was interrupted before python was written

        ok = MagicMock(returncode=0, stdout="", stderr="")
        with patch("subprocess.run", return_value=ok) as mock_sub:
            result = cli_runner.invoke(main, ["run", "def789ghi012"])

        assert result.exit_code == 0, result.output
        assert mock_sub.call_count == 3
        assert "venv" in mock_sub.call_args_list[0][0][0]

    def test_recreates_an_incomplete_shared_venv_for_json_runs(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        tmp_path = mock_cli_env[0]
        venv = tmp_path / ".venv"
        (venv / "bin").mkdir(parents=True)

        ok = MagicMock(returncode=0, stdout="", stderr="")
        with patch("subprocess.run", return_value=ok) as mock_sub:
            result = cli_runner.invoke(main, ["run", "def789ghi012", "--json"])

        payload = json.loads(result.stdout)
        assert payload["status"] == "ok", payload
        assert "venv" in mock_sub.call_args_list[0][0][0]

    def test_installs_per_run_requirements(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        tmp_path = mock_cli_env[0]
        # Pre-create shared venv
        venv = tmp_path / ".venv"
        ready_venv(venv)

        req = tmp_path / "scripts" / "def789ghi012" / "requirements.txt"
        req.write_text("httpx>=0.25")

        ok = MagicMock(returncode=0, stdout="", stderr="")
        with patch("subprocess.run", return_value=ok) as mock_sub:
            cli_runner.invoke(main, ["run", "def789ghi012"])

        # pip install -r requirements.txt + script run = 2 calls
        assert mock_sub.call_count == 2
        pip_call = mock_sub.call_args_list[0][0][0]
        assert "-r" in pip_call
        assert str(req) in [str(a) for a in pip_call]

    def test_uses_venv_python_for_execution(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        tmp_path = mock_cli_env[0]
        venv = tmp_path / ".venv"
        ready_venv(venv)

        ok = MagicMock(returncode=0, stdout="", stderr="")
        with patch("subprocess.run", return_value=ok) as mock_sub:
            cli_runner.invoke(main, ["run", "def789ghi012"])

        script_call = mock_sub.call_args_list[-1][0][0]
        assert ".venv" in str(script_call[0])


class TestRunCommandImportRetry:
    """Test automatic retry on ModuleNotFoundError."""

    def test_offers_install_on_import_error(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        tmp_path = mock_cli_env[0]
        venv = tmp_path / ".venv"
        ready_venv(venv)

        # 1st call: run with a watched stderr fails, 2nd: pip install, 3rd: retry succeeds
        def run(cmd, **kwargs):
            if "stderr" in kwargs:
                return failed_client("ModuleNotFoundError: No module named 'pandas'", kwargs)
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("subprocess.run", side_effect=run):
            with patch("questionary.confirm") as mock_confirm:
                mock_confirm.return_value.ask.return_value = True
                result = cli_runner.invoke(main, ["run", "def789ghi012"])
        assert "Missing dependency: pandas" in result.output
        assert "Installed" in result.output

    def test_user_declines_install(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        tmp_path = mock_cli_env[0]
        venv = tmp_path / ".venv"
        ready_venv(venv)

        with patch("subprocess.run", side_effect=lambda cmd, **kw: failed_client("ModuleNotFoundError: No module named 'foo'", kw)) as mock_sub:
            with patch("questionary.confirm") as mock_confirm:
                mock_confirm.return_value.ask.return_value = False
                result = cli_runner.invoke(main, ["run", "def789ghi012"])
        assert result.exit_code == 1
        mock_confirm.assert_called_once()
        mock_sub.assert_called_once()

    def test_non_import_error_passes_through(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        tmp_path = mock_cli_env[0]
        venv = tmp_path / ".venv"
        ready_venv(venv, pip=False)

        with patch("subprocess.run", side_effect=lambda cmd, **kw: failed_client("TypeError: something else broke", kw)):
            result = cli_runner.invoke(main, ["run", "def789ghi012"])
        assert result.exit_code == 1
        assert "TypeError: something else broke" in result.output


class Shown(io.StringIO):
    """The terminal's stderr, which tells the client once its first words are on it."""

    def __init__(self, seen: Path) -> None:
        super().__init__()
        self.seen = seen

    def write(self, text: str) -> int:
        self.seen.touch()
        return super().write(text)


@pytest.mark.parametrize("ending", ["\\n", "\\r", ""])
def test_the_progress_of_a_python_client_is_shown_while_it_runs(mock_cli_env, monkeypatch, ending):
    from reverse_api.cli import main

    folder = mock_cli_env[0] / "scripts" / "def789ghi012"
    (folder / "api_client.py").write_text(
        "import pathlib, sys, time\n"
        f"print('page 1 \\u4e2d', end='{ending}', file=sys.stderr, flush=True)\n"
        "until = time.monotonic() + 5\n"
        "while not pathlib.Path('seen').exists():\n"
        "    if time.monotonic() > until:\n"
        "        sys.exit('nobody saw the progress')\n"
        "    time.sleep(0.01)\n"
        "sys.exit('done')\n"
    )
    monkeypatch.setattr("reverse_api.cli.run.SharedVenv.under", lambda output_dir: MagicMock(is_ready=True, python=sys.executable))
    shown = Shown(folder / "seen")
    monkeypatch.setattr(sys, "stderr", shown)
    with pytest.raises(SystemExit) as ended:
        main.main(["run", "def789ghi012", "--no-interactive"])
    assert ended.value.code == 1
    assert shown.getvalue() == ("page 1 中\ndone\n" if ending else "page 1 中done\n")


class Closed(io.StringIO):
    """A stderr that nobody reads any more."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error

    def write(self, text: str) -> int:
        raise self.error


@pytest.mark.parametrize("error", [BrokenPipeError("Broken pipe"), ValueError("I/O operation on closed file")])
def test_a_client_whose_progress_nobody_reads_goes_on_to_its_end(mock_cli_env, monkeypatch, error):
    from reverse_api.cli import main

    folder = mock_cli_env[0] / "scripts" / "def789ghi012"
    (folder / "api_client.py").write_text(
        "import pathlib, sys\n"
        "for page in range(40):\n"
        "    print('page', page, 'x' * 9000, file=sys.stderr, flush=True)\n"
        "pathlib.Path('finished').touch()\n"
    )
    monkeypatch.setattr("reverse_api.cli.run.SharedVenv.under", lambda output_dir: MagicMock(is_ready=True, python=sys.executable))
    monkeypatch.setattr(sys, "stderr", Closed(error))
    with pytest.raises(SystemExit) as ended:
        main.main(["run", "def789ghi012", "--no-interactive"])
    assert ended.value.code == 0 and (folder / "finished").exists()


def test_a_stopped_run_does_not_wait_for_what_its_client_left_running(tmp_path, monkeypatch):
    import subprocess
    import time

    from reverse_api.cli import run

    left = []

    def stopped(cmd, **kwargs):
        left.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stderr=kwargs["stderr"]))
        raise KeyboardInterrupt

    monkeypatch.setattr(run.subprocess, "run", stopped)
    started = time.monotonic()
    try:
        with pytest.raises(KeyboardInterrupt):
            run._run_showing_stderr(["client"], tmp_path, {})
        assert time.monotonic() - started < 15
    finally:
        for process in left:
            process.kill()
            process.wait()


class TestRunCommandOutputMessages:
    """Test user-facing output messages."""

    def test_shows_running_message(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        tmp_path = mock_cli_env[0]
        venv = tmp_path / ".venv"
        ready_venv(venv, pip=False)

        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")):
            result = cli_runner.invoke(main, ["run", "def789ghi012"])
        # Rich soft-wraps at 80 columns when stdout is not a TTY, so a long tmp_path
        # (CI runners, some usernames) gets split across lines; join before matching.
        # str(Path) also keeps the assertion valid with Windows separators.
        expected = str(tmp_path / "scripts" / "def789ghi012")
        assert expected in result.output.replace("\n", "")

    def test_shows_run_id_in_output(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        tmp_path = mock_cli_env[0]
        venv = tmp_path / ".venv"
        ready_venv(venv, pip=False)

        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")):
            result = cli_runner.invoke(main, ["run", "def789ghi012"])
        assert "def789ghi012" in result.output

    def test_shared_venv_setup_message(self, cli_runner, mock_cli_env):
        from reverse_api.cli import main
        with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="", stderr="")):
            result = cli_runner.invoke(main, ["run", "def789ghi012"])
        assert "Setting up shared venv" in result.output
        assert "Shared venv ready" in result.output


# ---------------------------------------------------------------------------
# _extract_missing_module
# ---------------------------------------------------------------------------

class TestExtractMissingModule:
    """Test _extract_missing_module validation against crafted error messages."""

    def test_plain_module_name(self):
        from reverse_api.runs.scripts import missing_module as _extract_missing_module
        stderr = "ModuleNotFoundError: No module named 'requests'"
        assert _extract_missing_module(stderr) == "requests"

    def test_dotted_module_returns_top_level(self):
        from reverse_api.runs.scripts import missing_module as _extract_missing_module
        stderr = "ModuleNotFoundError: No module named 'bs4.element'"
        assert _extract_missing_module(stderr) == "bs4"

    def test_no_match_returns_none(self):
        from reverse_api.runs.scripts import missing_module as _extract_missing_module
        assert _extract_missing_module("SyntaxError: invalid syntax") is None

    def test_pip_option_injection_rejected(self):
        from reverse_api.runs.scripts import missing_module as _extract_missing_module
        stderr = "ModuleNotFoundError: No module named '--index-url=https://evil.example'"
        assert _extract_missing_module(stderr) is None

    def test_spaces_rejected(self):
        from reverse_api.runs.scripts import missing_module as _extract_missing_module
        stderr = "ModuleNotFoundError: No module named '-q evil-package'"
        assert _extract_missing_module(stderr) is None

    def test_hyphen_rejected(self):
        from reverse_api.runs.scripts import missing_module as _extract_missing_module
        stderr = "ModuleNotFoundError: No module named 'evil-package'"
        assert _extract_missing_module(stderr) is None

    def test_too_long_rejected(self):
        from reverse_api.runs.scripts import missing_module as _extract_missing_module
        stderr = f"ModuleNotFoundError: No module named '{'a' * 65}'"
        assert _extract_missing_module(stderr) is None

    def test_trailing_newline_rejected(self):
        from reverse_api.runs.scripts import missing_module as _extract_missing_module
        stderr = "ModuleNotFoundError: No module named 'requests\n'"
        assert _extract_missing_module(stderr) is None


# ---------------------------------------------------------------------------
# build_script_commands tests
# ---------------------------------------------------------------------------

class TestBuildScriptCommands:
    """Test per-language command dispatch for the run subcommand."""

    def test_javascript(self, tmp_path):
        from reverse_api.runs.clients import build_script_commands
        script = tmp_path / "api_client.js"
        steps, tool = build_script_commands(script)
        assert steps == [["node", str(script)]]
        assert tool == "node"

    def test_typescript(self, tmp_path):
        from reverse_api.runs.clients import build_script_commands
        script = tmp_path / "api_client.ts"
        steps, tool = build_script_commands(script, ("--flag",))
        assert steps == [["npx", "tsx", str(script), "--flag"]]
        assert tool == "npx"

    def test_typescript_starts_the_tsx_of_the_client_without_npx(self, tmp_path):
        from reverse_api.runs.clients import build_script_commands
        script = tmp_path / "api_client.ts"
        tsx = tmp_path / "node_modules" / "tsx" / "dist" / "cli.mjs"
        tsx.parent.mkdir(parents=True)
        tsx.touch()
        steps, tool = build_script_commands(script, ("--flag",))
        assert steps == [["node", str(tsx), str(script), "--flag"]]
        assert tool == "node"

    def test_go(self, tmp_path):
        from reverse_api.runs.clients import build_script_commands
        script = tmp_path / "api_client.go"
        steps, tool = build_script_commands(script)
        assert steps == [["go", "run", str(script)]]
        assert tool == "go"

    def test_java(self, tmp_path):
        from reverse_api.runs.clients import build_script_commands
        script = tmp_path / "api_client.java"
        steps, tool = build_script_commands(script)
        assert steps == [["mvn", "-q", "-f", "pom.xml", "compile", "exec:exec"]]
        assert tool == "mvn"

    def test_java_rejects_script_args(self, tmp_path):
        from reverse_api.runs.clients import build_script_commands
        with pytest.raises(ValueError, match="not supported for Java"):
            build_script_commands(tmp_path / "api_client.java", ("--x",))

    def test_csharp_passes_args_after_separator(self, tmp_path):
        from reverse_api.runs.clients import build_script_commands
        script = tmp_path / "api_client.cs"
        steps, tool = build_script_commands(script, ("--x",))
        assert steps == [["dotnet", "run", "--project", str(tmp_path / "ApiClient.csproj"), "--", "--x"]]
        assert tool == "dotnet"

    def test_php(self, tmp_path):
        from reverse_api.runs.clients import build_script_commands
        script = tmp_path / "api_client.php"
        steps, tool = build_script_commands(script)
        assert steps == [["php", str(script)]]
        assert tool == "php"

    def test_ruby(self, tmp_path):
        from reverse_api.runs.clients import build_script_commands
        script = tmp_path / "api_client.rb"
        steps, tool = build_script_commands(script)
        assert steps == [["ruby", str(script)]]
        assert tool == "ruby"

    def test_c_compiles_then_runs_with_vendored_cjson(self, tmp_path):
        from reverse_api.runs.clients import build_script_commands
        script = tmp_path / "api_client.c"
        (tmp_path / "cJSON.c").write_text("")
        steps, tool = build_script_commands(script, ("--x",))
        binary = str(tmp_path / "api_client")
        assert steps == [
            ["cc", str(script), str(tmp_path / "cJSON.c"), "-lcurl", "-o", binary],
            [binary, "--x"],
        ]
        assert tool == "cc"

    def test_c_without_cjson(self, tmp_path):
        from reverse_api.runs.clients import build_script_commands
        script = tmp_path / "api_client.c"
        steps, _ = build_script_commands(script)
        assert steps[0] == ["cc", str(script), "-lcurl", "-o", str(tmp_path / "api_client")]

    def test_powershell(self, tmp_path):
        from reverse_api.runs.clients import build_script_commands
        script = tmp_path / "api_client.psm1"
        (tmp_path / "Example.ps1").write_text("", encoding="utf-8")
        steps, tool = build_script_commands(script)
        example = str(tmp_path / "Example.ps1")
        assert steps == [["pwsh", "-NoProfile", "-File", example]]
        assert tool == "pwsh"

    def test_unsupported_extension_raises(self, tmp_path):
        from reverse_api.runs.clients import build_script_commands
        with pytest.raises(ValueError, match="unsupported script type"):
            build_script_commands(tmp_path / "api_client.xyz")

    def test_relative_script_path_resolved_to_absolute(self, tmp_path, monkeypatch):
        """Relative script paths (from a relative output_dir) must become
        absolute in the argv: callers run with cwd=script.parent, which would
        otherwise re-anchor the relative path and fail to start."""
        from reverse_api.runs.clients import build_script_commands
        monkeypatch.chdir(tmp_path)
        d = Path("out") / "scripts" / "run1"
        d.mkdir(parents=True)
        script = d / "api_client.js"
        steps, _ = build_script_commands(script)
        assert steps == [["node", str(tmp_path.resolve() / d / "api_client.js")]]

    def test_paths_with_spaces_stay_intact_in_argv(self, tmp_path):
        """argv lists are passed to subprocess without a shell, so spaced
        paths must survive as single arguments — no quoting layer involved."""
        from reverse_api.runs.clients import build_script_commands
        d = tmp_path / "my scripts"
        d.mkdir()
        script = d / "api_client.php"
        steps, _ = build_script_commands(script)
        assert steps == [["php", str(script)]]
