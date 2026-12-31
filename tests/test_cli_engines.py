"""What the CLI hands each SDK's engine, in engineer and agent mode, fresh and resumed.

Only Claude's engine reads the generic ``model`` argument; every other SDK takes its own
model option, so ``model`` is compared for Claude only.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from reverse_api.cli import runs as cli_runs
from reverse_api.config import ConfigManager
from reverse_api.runs import capture, context
from reverse_api.runs.session import SessionManager

ENGINES = {
    ("engineer", "claude"): "reverse_api.engines.claude.engineer.ClaudeEngineer",
    ("engineer", "opencode"): "reverse_api.engines.opencode.engineer.OpenCodeEngineer",
    ("engineer", "copilot"): "reverse_api.engines.copilot.engineer.CopilotEngineer",
    ("engineer", "cursor"): "reverse_api.engines.cursor.engineer.CursorEngineer",
    ("engineer", "codex"): "reverse_api.engines.codex.engineer.CodexEngineer",
    ("engineer", "hermes"): "reverse_api.engines.hermes.engineer.HermesEngineer",
    ("engineer", "antigravity"): "reverse_api.engines.antigravity.engineer.AntigravityEngineer",
    ("agent", "claude"): "reverse_api.engines.claude.agent.ClaudeAutoEngineer",
    ("agent", "opencode"): "reverse_api.engines.opencode.agent.OpenCodeAutoEngineer",
    ("agent", "copilot"): "reverse_api.engines.copilot.agent.CopilotAutoEngineer",
    ("agent", "cursor"): "reverse_api.engines.cursor.agent.CursorAutoEngineer",
    ("agent", "codex"): "reverse_api.engines.codex.agent.CodexAutoEngineer",
    ("agent", "antigravity"): "reverse_api.engines.antigravity.agent.AntigravityAutoEngineer",
}

CONFIG = {
    "claude_code_model": "claude-opus-5-5",
    "opencode_provider": "opencode",
    "opencode_model": "big-pickle",
    "copilot_model": "gpt-6",
    "cursor_model": "grok-4.7",
    "cursor_web_search": False,
    "cursor_setting_sources": ["project"],
    "codex_model": "gpt-6.3-astra",
    "codex_effort": "xhigh",
    "codex_home": "/codex-home",
    "hermes_model": "hermes-5",
    "hermes_provider": "nous",
    "hermes_max_turns": 40,
    "antigravity_model": "gemini-4-neon",
    "antigravity_thinking_level": "high",
    "output_language": "go",
    "real_time_sync": False,
}

COMMON = {
    "engineer": {
        "run_id": "run1",
        "har_path": "<tmp>/har/run1/recording.har",
        "prompt": "the jobs api",
        "additional_instructions": None,
        "output_dir": "<tmp>",
        "enable_sync": False,
        "is_fresh": False,
        "output_language": "go",
        "extras": ("receipt",),
        "interactive": False,
    },
    "agent": {
        "prompt": "the jobs api",
        "output_dir": "<tmp>",
        "agent_provider": "auto",
        "enable_sync": False,
        "output_language": "go",
        "extras": ("receipt",),
        "interactive": False,
        "headless": True,
        "start_url": "https://jobs.example",
    },
}

# Per case (mode, sdk, how): the SDK's own options. Taken from main before the SDK registry.
CURSOR = {"cursor_web_search": False, "cursor_setting_sources": ["project"]}
EXPECTED: dict[tuple[str, str, str], dict[str, Any]] = {
    ('engineer', 'claude', 'configured'): {'model': 'claude-opus-5-5'},
    ('engineer', 'claude', 'chosen'): {'model': 'chosen-model'},
    ('engineer', 'claude', 'resumed'): {'model': 'resumed-model'},
    ('engineer', 'opencode', 'configured'): {'opencode_provider': 'opencode', 'opencode_model': 'big-pickle'},
    ('engineer', 'opencode', 'chosen'): {'opencode_provider': 'opencode', 'opencode_model': 'big-pickle'},
    ('engineer', 'opencode', 'resumed'): {'opencode_provider': 'resumed-provider', 'opencode_model': 'resumed-model'},
    ('engineer', 'copilot', 'configured'): {'copilot_model': 'gpt-6'},
    ('engineer', 'copilot', 'chosen'): {'copilot_model': 'gpt-6'},
    ('engineer', 'copilot', 'resumed'): {'copilot_model': 'resumed-model'},
    ('engineer', 'cursor', 'configured'): {'cursor_model': 'grok-4.7', **CURSOR, 'in_run_folder': True},
    ('engineer', 'cursor', 'chosen'): {'cursor_model': 'chosen-model', **CURSOR, 'in_run_folder': True},
    ('engineer', 'cursor', 'resumed'): {'cursor_model': 'resumed-model', **CURSOR, 'in_run_folder': False},
    ('engineer', 'codex', 'configured'): {'codex_model': 'gpt-6.3-astra', 'codex_effort': 'xhigh', 'codex_home': '/codex-home'},
    ('engineer', 'codex', 'chosen'): {'codex_model': 'chosen-model', 'codex_effort': 'xhigh', 'codex_home': '/codex-home'},
    ('engineer', 'codex', 'resumed'): {'codex_model': 'resumed-model', 'codex_effort': 'xhigh', 'codex_home': '/codex-home'},
    ('engineer', 'hermes', 'configured'): {'hermes_model': 'hermes-5', 'hermes_provider': 'nous', 'hermes_max_turns': 40},
    ('engineer', 'hermes', 'chosen'): {'hermes_model': 'hermes-5', 'hermes_provider': 'nous', 'hermes_max_turns': 40},
    ('engineer', 'hermes', 'resumed'): {'hermes_model': 'resumed-model', 'hermes_provider': 'nous', 'hermes_max_turns': 40},
    ('engineer', 'antigravity', 'configured'): {'antigravity_model': 'gemini-4-neon', 'antigravity_thinking_level': 'high'},
    ('engineer', 'antigravity', 'chosen'): {'antigravity_model': 'chosen-model', 'antigravity_thinking_level': 'high'},
    ('engineer', 'antigravity', 'resumed'): {'antigravity_model': 'resumed-model', 'antigravity_thinking_level': 'high'},
    ('agent', 'claude', 'configured'): {'model': 'claude-opus-5-5'},
    ('agent', 'claude', 'chosen'): {'model': 'chosen-model'},
    ('agent', 'claude', 'resumed'): {'model': 'resumed-model'},
    ('agent', 'opencode', 'configured'): {'opencode_provider': 'opencode', 'opencode_model': 'big-pickle'},
    ('agent', 'opencode', 'chosen'): {'opencode_provider': 'opencode', 'opencode_model': 'chosen-model'},
    ('agent', 'opencode', 'resumed'): {'opencode_provider': 'resumed-provider', 'opencode_model': 'resumed-model'},
    ('agent', 'copilot', 'configured'): {'copilot_model': 'gpt-6'},
    ('agent', 'copilot', 'chosen'): {'copilot_model': 'chosen-model'},
    ('agent', 'copilot', 'resumed'): {'copilot_model': 'resumed-model'},
    ('agent', 'cursor', 'configured'): {'cursor_model': 'grok-4.7', **CURSOR, 'in_run_folder': True},
    ('agent', 'cursor', 'chosen'): {'cursor_model': 'chosen-model', **CURSOR, 'in_run_folder': True},
    ('agent', 'cursor', 'resumed'): {'cursor_model': 'resumed-model', **CURSOR, 'in_run_folder': False},
    ('agent', 'codex', 'configured'): {'codex_model': 'gpt-6.3-astra', 'codex_effort': 'xhigh', 'codex_home': '/codex-home'},
    ('agent', 'codex', 'chosen'): {'codex_model': 'chosen-model', 'codex_effort': 'xhigh', 'codex_home': '/codex-home'},
    ('agent', 'codex', 'resumed'): {'codex_model': 'resumed-model', 'codex_effort': 'xhigh', 'codex_home': '/codex-home'},
    ('agent', 'antigravity', 'configured'): {'antigravity_model': 'gemini-4-neon', 'antigravity_thinking_level': 'high'},
    ('agent', 'antigravity', 'chosen'): {'antigravity_model': 'chosen-model', 'antigravity_thinking_level': 'high'},
    ('agent', 'antigravity', 'resumed'): {'antigravity_model': 'resumed-model', 'antigravity_thinking_level': 'high'},
}


def observe(mode: str, sdk: str, how: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    config = ConfigManager(tmp_path / "config.json")
    config.config.update({**CONFIG, "sdk": sdk})
    monkeypatch.setattr(context, "config_manager", config)
    monkeypatch.setattr(context, "session_manager", SessionManager(tmp_path / "history.json"))
    engine = MagicMock()
    engine.return_value.analyze_and_generate = AsyncMock(return_value=None)
    engine.return_value.work_dir = tmp_path / "work"
    monkeypatch.setattr(ENGINES[(mode, sdk)], engine)

    model = "chosen-model" if how == "chosen" else None
    resume = None
    if how == "resumed":
        session = {"id": "session-1", "sdk": sdk, "model": "resumed-model", "provider": "resumed-provider", "cost": 1.5, "mode": mode}
        resume = {"run_id": "run1", "prompt": "the jobs api", "sdk": sdk, "mode": "auto", "usage": {}, "sdk_session": session}
        model = "resumed-model"  # as resume_run hands it over

    if mode == "engineer":
        har = tmp_path / "har" / "run1" / "recording.har"
        har.parent.mkdir(parents=True, exist_ok=True)
        har.write_text("{}")
        cli_runs.run_engineer("run1", har_path=har, prompt="the jobs api", model=model, output_dir=str(tmp_path), interactive=False, resume=resume)
    else:
        capture.run_auto_capture(
            prompt="the jobs api", url="https://jobs.example", model=model, output_dir=str(tmp_path),
            agent_provider="auto", interactive=False, headless=True, resume=resume,
        )

    def plain(value: Any) -> Any:
        if isinstance(value, Path):
            return value.as_posix().replace(tmp_path.as_posix(), "<tmp>")
        return value.replace(str(tmp_path), "<tmp>") if isinstance(value, str) else value

    kwargs = {key: plain(value) for key, value in engine.call_args.kwargs.items()}
    if mode == "agent":
        run_id = kwargs.pop("run_id")
        assert run_id == "run1" or not resume
    for key, value in COMMON[mode].items():
        assert kwargs.pop(key) == value, key
    assert kwargs.pop("sdk") == sdk
    assert kwargs.pop("verbose", True) is True  # the engine's default when the CLI leaves it out
    engine.return_value.analyze_and_generate.assert_awaited_once()
    if sdk != "claude":
        kwargs.pop("model", None)
    after = vars(engine.return_value)
    if resume:
        assert (after["resume_session"], after["cost_before"]) == ("session-1", 1.5)
    elif mode == "engineer":
        assert (after["resume_session"], after["cost_before"]) == (None, 0.0)
    else:
        assert "resume_session" not in after
    if mode == "agent" and resume:
        # A resumed stretch records its own capture, apart from another resume started in the same second.
        assert re.fullmatch(r"run1-\d+-[0-9a-f]{6}", after["mcp_run_id"])
    return kwargs


CASES = [(mode, sdk, how) for (mode, sdk) in ENGINES for how in ("configured", "chosen", "resumed")]


@pytest.mark.parametrize("mode,sdk,how", CASES)
def test_the_engine_gets_the_sdks_options(tmp_path, monkeypatch, mode, sdk, how):
    assert observe(mode, sdk, how, tmp_path, monkeypatch) == EXPECTED[(mode, sdk, how)]


def run_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sdk: str, engine_path: str, **config: Any) -> MagicMock:
    settings = ConfigManager(tmp_path / "config.json")
    settings.config.update({**CONFIG, "sdk": sdk, **config})
    monkeypatch.setattr(context, "config_manager", settings)
    monkeypatch.setattr(context, "session_manager", SessionManager(tmp_path / "history.json"))
    engine = MagicMock()
    engine.return_value.analyze_and_generate = AsyncMock(return_value=None)
    engine.return_value.work_dir = tmp_path / "work"
    monkeypatch.setattr(engine_path, engine)
    return engine


def har(tmp_path: Path) -> Path:
    path = tmp_path / "har" / "run1" / "recording.har"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")
    return path


def test_a_resumed_session_runs_on_its_own_sdk_whatever_the_settings_say(tmp_path, monkeypatch):
    engine = run_engine(tmp_path, monkeypatch, "claude", ENGINES[("engineer", "opencode")])
    session = {"id": "s1", "sdk": "opencode", "model": "kimi-k3", "provider": "zen", "cost": 0.0}
    resume = {"run_id": "run1", "prompt": "p", "usage": {}, "sdk_session": session}
    cli_runs.run_engineer("run1", har_path=har(tmp_path), prompt="p", model="kimi-k3", output_dir=str(tmp_path), interactive=False, resume=resume)
    kwargs = engine.call_args.kwargs
    assert (kwargs["sdk"], kwargs["opencode_provider"], kwargs["opencode_model"]) == ("opencode", "zen", "kimi-k3")


@pytest.mark.parametrize("sdk,key,expected", [("copilot", "copilot_model", "custom"), ("opencode", "opencode_model", "custom")])
def test_an_empty_model_setting_falls_back_to_the_chosen_model(tmp_path, monkeypatch, sdk, key, expected):
    engine = run_engine(tmp_path, monkeypatch, sdk, ENGINES[("engineer", sdk)], **{key: ""})
    cli_runs.run_engineer("run1", har_path=har(tmp_path), prompt="p", model="custom", output_dir=str(tmp_path), interactive=False)
    assert engine.call_args.kwargs[key] == expected


@pytest.mark.parametrize("name", ["codx", "Codex"])
def test_an_sdk_rae_does_not_know_never_runs_on_claude(tmp_path, monkeypatch, name):
    engine = run_engine(tmp_path, monkeypatch, name, ENGINES[("engineer", "claude")])
    result = cli_runs.run_engineer("run1", har_path=har(tmp_path), prompt="p", output_dir=str(tmp_path), interactive=False)
    assert engine.call_args is None and result["error_kind"] == "config_invalid"


def test_hermes_refuses_agent_mode_before_recording_a_run(tmp_path, monkeypatch):
    import click

    run_engine(tmp_path, monkeypatch, "hermes", ENGINES[("engineer", "hermes")])
    with pytest.raises(click.ClickException, match="hermes backend engineers a saved capture"):
        capture.run_auto_capture(prompt="p", output_dir=str(tmp_path), agent_provider="auto", interactive=False, headless=True)
    assert context.session_manager.get_history() == []


@pytest.mark.parametrize("sdk,key,expected", [("opencode", "opencode_model", "big-pickle"), ("copilot", "copilot_model", "gpt-6")])
def test_an_empty_agent_model_leaves_the_choice_to_the_settings(tmp_path, monkeypatch, sdk, key, expected):
    engine = run_engine(tmp_path, monkeypatch, sdk, ENGINES[("agent", sdk)])
    capture.run_auto_capture(prompt="p", model="", output_dir=str(tmp_path), agent_provider="auto", interactive=False, headless=True)
    assert engine.call_args.kwargs[key] == expected


@pytest.mark.parametrize("mode", ["agent", "engineer"])
def test_a_mixed_case_sdk_in_history_reopens_the_claude_session(tmp_path, monkeypatch, mode):
    engine = run_engine(tmp_path, monkeypatch, "codex", ENGINES[(mode, "claude")])
    session = {"id": "s1", "sdk": "Codex", "mode": mode, "model": "claude-opus-5-5", "output_dir": str(tmp_path)}
    context.session_manager.add_run("run1", "p", mode="auto", paths={"har_dir": str(har(tmp_path).parent)})
    context.session_manager.update_run("run1", sdk_session=session)
    cli_runs.resume_run("run1")
    assert engine.call_args.kwargs["sdk"] == "claude" and engine.call_args.kwargs["model"] == "claude-opus-5-5"
    assert engine.return_value.resume_session == "s1"
