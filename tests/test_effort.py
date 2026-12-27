"""--effort: how hard the model thinks, for one command."""

import json
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from reverse_api.cli import main
from reverse_api.cli.batch import Job, Options, _command
from reverse_api.engines import effort
from reverse_api.engines.claude.options import build_sdk_effort
from reverse_api.repl.app import Session
from reverse_api.runs import context


@pytest.mark.parametrize(
    "sdk,model,level,works",
    [
        ("claude", "claude-opus-5-6", "xhigh", True),
        ("claude", "claude-sonnet-5-6", "xhigh", True),
        ("claude", "claude-opus-5-5", "xhigh", True),
        ("claude", "claude-opus-5-5", "low", True),
        ("claude", "claude-opus-5-5", "ultra", False),
        ("claude", "claude-sonnet-4-6", "max", True),
        ("claude", "claude-sonnet-4-6", "xhigh", False),
        ("claude", "claude-haiku-4-5", "high", False),
        ("claude", "claude-opus-4-5-20251101", "max", False),
        ("codex", None, "ultra", True),
        ("antigravity", "gemini-4-hydrogen", "max", False),
        ("cursor", "composer-2.5", "high", False),
    ],
)
def test_a_level_must_exist_on_the_model(sdk, model, level, works):
    assert (effort.refusal(sdk, model, level) is None) is works


@pytest.mark.parametrize("command", [["agent", "-p", "jobs"], ["engineer", "abc123def456"]])
def test_the_flag_sets_the_effort_of_the_run_and_is_not_saved(command):
    seen = []
    target = "run_agent_capture" if command[0] == "agent" else "run_engineer"
    context.config_manager.set("claude_effort", "medium")
    with patch(f"reverse_api.cli.runs.{target}", side_effect=lambda *a, **k: seen.append(build_sdk_effort("claude-opus-5-5"))):
        CliRunner().invoke(main, [*command, "--json", "-m", "claude-opus-5-5", "--effort", "xhigh"])
    assert seen == [{"effort": "xhigh"}]
    assert json.loads(context.config_manager.config_path.read_text())["claude_effort"] == "medium"


@pytest.mark.parametrize("command", [["agent", "-p", "jobs"], ["engineer", "abc123def456"]])
@pytest.mark.parametrize("mode", ["--json", "--dry-run"])
def test_a_level_the_model_lacks_is_a_misuse(command, mode):
    result = CliRunner().invoke(main, [*command, mode, "-m", "claude-haiku-4-5", "--effort", "high"])
    payload = json.loads(result.stdout)
    assert result.exit_code == 2 and payload["error_kind"] == "misuse" and "claude-haiku-4-5" in payload["error"]


def test_batch_hands_the_effort_to_each_run():
    options = Options("claude-opus-5-5", None, True, 1, None, None, None, "high")
    assert "--effort=high" in _command(Job("https://example.com", "jobs"), options, None)


def test_an_effort_picked_in_the_session_takes_over():
    effort.choose("claude", "max")
    assert context.config_manager.get("claude_effort") == "max"
    context.config_manager.set("sdk", "claude")
    assert context.config_manager.get("claude_effort") == "max", "another setting leaves it alone"
    assert context.config_manager.get("codex_effort") is None, "nor does it reach another SDK"
    context.config_manager.set("claude_effort", "high")
    assert context.config_manager.get("claude_effort") == "high"


@pytest.mark.parametrize("flag", ["xhigh", None])
@pytest.mark.parametrize("picker", ["/model", "/settings"])
def test_only_an_explicit_effort_choice_is_saved(flag, picker):
    cfg = context.config_manager
    saved = "medium" if flag else "xhigh"
    cfg.update({"claude_code_model": "claude-opus-5-5", "claude_effort": saved})
    if flag:
        effort.choose("claude", flag)
    session = Session()
    model = "claude-sonnet-4-6"
    if picker == "/model":
        session.menus.set_model(model)
    else:
        session.preferences.save_setting("claude_code_model", model)
    session.preferences.save_setting("generate_cli", not cfg.get("generate_cli"))
    assert session.st.effort == cfg.get("claude_effort") == "high"
    assert build_sdk_effort(model) == {"effort": "high"}
    assert json.loads(cfg.config_path.read_text())["claude_effort"] == saved
    session.run_command("/effort")
    session.menus.choose()
    assert json.loads(cfg.config_path.read_text())["claude_effort"] == "high"
    assert effort.chosen_for("claude_effort") is None


def test_cycling_effort_saves_the_level_shown():
    cfg = context.config_manager
    cfg.set("claude_effort", "low")
    effort.choose("claude", "medium")
    session = Session()
    session.menus.cycle_effort()
    assert session.st.effort == cfg.get("claude_effort") == "high"
    assert json.loads(cfg.config_path.read_text())["claude_effort"] == "high"


def test_the_opening_model_gets_the_same_fallback_in_the_session():
    cfg = context.config_manager
    cfg.set("claude_effort", "xhigh")
    session = Session()
    session.st.model = "claude-sonnet-4-6"
    session.update_checked = True
    session.start_first()
    assert session.st.effort_label == "high"
    assert json.loads(cfg.config_path.read_text())["claude_effort"] == "xhigh"


@pytest.mark.parametrize("model,level", [("claude-sonnet-4-6", "xhigh"), ("claude-opus-4-5", "max")])
def test_an_unsupported_saved_level_falls_back_with_a_warning(model, level):
    cfg = context.config_manager
    cfg.set("claude_effort", level)
    with pytest.warns(UserWarning, match=rf"{level}.*{model}.*high"):
        assert build_sdk_effort(model) == {"effort": "high"}
    assert cfg.get("claude_effort") == level
    assert build_sdk_effort("claude-opus-5-5") == {"effort": level}
    assert build_sdk_effort("claude-haiku-4-5") == {}


@pytest.mark.parametrize(
    "model,works",
    [("claude-opus-5-6", True), ("claude-sonnet-5", True), ("gpt-5", False), ("claude", False), ("--json", False)],
)
def test_any_claude_model_can_be_named(model, works):
    # A dry run also fails on a machine without Node or Chrome, with another code.
    assert (CliRunner().invoke(main, ["agent", "-p", "jobs", "--dry-run", f"--model={model}"]).exit_code != 2) is works


def test_an_empty_level_is_refused_and_a_command_leaves_nothing_to_the_next():
    invoke = CliRunner().invoke
    assert invoke(main, ["agent", "-p", "jobs", "--dry-run", "--effort="]).exit_code == 2
    assert invoke(main, ["agent", "-p", "jobs", "--dry-run", "-m", "claude-opus-5-5", "--effort", "max"]).exit_code != 2
    invoke(main, ["agent", "-p", "jobs", "--dry-run"])
    assert context.config_manager.get("claude_effort") is None


def test_the_flag_does_not_swallow_isolated():
    result = CliRunner().invoke(main, ["agent", "-p", "jobs", "--json", "--effort", "--isolated"])
    payload = json.loads(result.stdout)
    assert result.exit_code == 2 and payload["error_kind"] == "misuse" and "--effort" in payload["error"]
    assert payload["prompt"] is None and "--isolated" not in result.output
