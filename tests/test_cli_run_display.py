"""list, show and run on real histories: prompts with brackets, runs saved outside the default folder, failed installs."""

import json
import subprocess
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from reverse_api import cli
from reverse_api.engineer import ClaudeEngineer
from reverse_api.session import SessionManager

PROMPT = "get [/api/v1] for [slug]"


@pytest.fixture
def history(tmp_path, monkeypatch):
    sm = SessionManager(tmp_path / "history.json")
    monkeypatch.setattr(cli, "session_manager", sm)
    config = MagicMock(get=lambda key, default=None: str(tmp_path / "default") if key == "output_dir" else default)
    monkeypatch.setattr(cli, "config_manager", config)
    monkeypatch.setattr(cli.console, "_width", 300)
    return sm


def saved_run(base, run_id, folder="scripts", file="api_client.py"):
    (base / folder / run_id).mkdir(parents=True)
    (base / folder / run_id / file).write_text("")
    (base / "har" / run_id).mkdir(parents=True)
    (base / "har" / run_id / "recording.har").write_text('{"log": {"entries": [{}]}}')
    (base / "messages").mkdir()
    (base / "messages" / f"{run_id}.jsonl").write_text("")
    return {"har_dir": str(base / "har" / run_id), "script_path": str(base / folder / run_id / file)}


@pytest.mark.parametrize("args", [["list"], ["list", "--full"], ["show"], ["run", "run1", "--ls"]])
def test_a_prompt_with_brackets_shows_as_typed(history, tmp_path, args):
    history.add_run("run1", PROMPT, timestamp="2026-01-01", paths=saved_run(tmp_path / "default", "run1"))
    result = CliRunner().invoke(cli.main, args)
    assert result.exit_code == 0, result.output
    assert PROMPT in result.output


@pytest.mark.parametrize(("mode", "folder", "file"), [("client", "scripts", "api_client.py"), ("docs", "docs", "openapi.json")])
def test_show_finds_a_run_saved_with_output_dir(history, tmp_path, mode, folder, file):
    history.add_run("run1", "p", output_mode=mode, paths=saved_run(tmp_path / "custom", "run1", folder, file))
    shown = json.loads(CliRunner().invoke(cli.main, ["show", "run1", "--json"]).output)
    assert shown["files"] == [file] and shown["har_entries"] == 1
    assert shown["har_dir_exists"] and shown["messages_path_exists"] and shown["script_dir_exists"]


def test_a_failed_pip_install_is_a_clean_error(history, tmp_path):
    paths = saved_run(tmp_path / "default", "run1")
    (tmp_path / "default/scripts/run1/requirements.txt").write_text("nope")
    (tmp_path / "default/.venv").mkdir()
    history.add_run("run1", "p", paths=paths)
    with patch("subprocess.run", side_effect=subprocess.CalledProcessError(1, ["pip"])):
        result = CliRunner().invoke(cli.main, ["run", "run1", "--no-interactive"])
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit)
    assert "could not prepare the Python environment" in result.output


@pytest.mark.parametrize(("multi", "picked"), [(False, "OAuth - PKCE - browser flow"), (True, ["OAuth - PKCE - browser flow"])])
async def test_an_option_label_holding_a_dash_is_answered_whole(tmp_path, multi, picked):
    eng = ClaudeEngineer(run_id="run1", har_path=tmp_path / "x.har", prompt="p", output_dir=str(tmp_path))
    question = {"question": "auth?", "multiSelect": multi, "options": [{"label": "OAuth - PKCE", "description": "browser flow"}, {"label": "key"}]}
    with patch(f"questionary.{'checkbox' if multi else 'select'}", return_value=MagicMock(ask_async=AsyncMock(return_value=picked))):
        assert await eng._ask_user_questions([question]) == {"auth?": "OAuth - PKCE"}
