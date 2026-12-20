"""Each SDK runs both modes through one conversation loop, and reports a stop the same way in each."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from reverse_api.sdks import SDKS
from tests import test_agent_mode

MODEL_OPTIONS = {
    "claude": {"model": "claude-sonnet-4-6"},
    "opencode": {"opencode_provider": "anthropic", "opencode_model": "claude-opus-4-6"},
    "copilot": {"copilot_model": "gpt-5"},
    "cursor": {"cursor_model": "composer-2.5"},
    "codex": {},
}


def engineer(sdk: str, tmp_path: Path) -> Any:
    har = tmp_path / "har" / "run1" / "recording.har"
    har.parent.mkdir(parents=True, exist_ok=True)
    har.write_text("{}")
    return SDKS[sdk].engineer_class()(
        run_id="run1", har_path=har, prompt="the jobs api", output_dir=str(tmp_path), sdk=sdk, interactive=False, **MODEL_OPTIONS[sdk]
    )


def engine(mode: str, sdk: str, tmp_path: Path) -> Any:
    return test_agent_mode.build(sdk, tmp_path, "auto") if mode == "agent" else engineer(sdk, tmp_path)


@pytest.mark.parametrize("mode", ["engineer", "agent"])
@pytest.mark.parametrize("sdk", ["claude", "opencode", "copilot", "codex"])
async def test_a_stop_is_raised_again_with_what_the_run_had_finished(tmp_path, monkeypatch, mode, sdk):
    # The fake runtimes stop the run where it hands over its configuration, as Esc would.
    monkeypatch.setattr(test_agent_mode, "Stop", asyncio.CancelledError)
    eng = engine(mode, sdk, tmp_path)
    test_agent_mode.Runtime(sdk, eng, monkeypatch)

    with pytest.raises(asyncio.CancelledError) as stop:
        await eng.analyze_and_generate()

    assert stop.value.partial_result is None  # type: ignore[attr-defined]  # no turn had finished


@pytest.mark.parametrize("mode", ["engineer", "agent"])
@pytest.mark.parametrize("sdk", ["cursor", "hermes"])
async def test_a_stop_during_a_follow_up_keeps_the_finished_turn(tmp_path, monkeypatch, mode, sdk):
    if sdk == "hermes" and mode == "agent":
        pytest.skip("hermes has no agent mode")
    if sdk == "hermes":
        eng = SDKS["hermes"].engineer_class()(
            run_id="run1", har_path=tmp_path / "recording.har", prompt="p", output_dir=str(tmp_path), sdk="hermes", interactive=True
        )
        monkeypatch.setattr("reverse_api.hermes_engineer.hermes_binary", lambda: "/usr/bin/hermes")
    else:
        eng = engine(mode, "cursor", tmp_path)
        eng.interactive = True
        monkeypatch.setenv("CURSOR_API_KEY", "test-key")
        monkeypatch.setattr("reverse_api.cursor_engineer._ensure_cursor_bridge_deps", lambda: None)
    eng.ui = MagicMock()
    (eng.scripts_dir / eng._get_client_filename()).write_text("print('jobs')\n")
    turns = [({"agentId": "a1"}, 10), (asyncio.CancelledError(), 25)]

    async def one_turn(*_: Any, **__: Any) -> dict[str, Any]:
        turn, tokens = turns.pop(0)
        eng.usage_metadata["input_tokens"] = tokens  # the SDK's running count, the stopped turn's included
        if isinstance(turn, BaseException):
            raise turn
        return turn

    monkeypatch.setattr(eng, "_one_turn", one_turn)
    monkeypatch.setattr(eng, "_prompt_follow_up", AsyncMock(return_value="add pagination"))

    with pytest.raises(asyncio.CancelledError) as stop:
        await eng.analyze_and_generate()

    finished = stop.value.partial_result  # type: ignore[attr-defined]
    assert finished["script_path"] == str(eng.scripts_dir / eng._get_client_filename())
    assert finished["usage"]["input_tokens"] == 10  # the finished turn's, not the stopped one's


@pytest.mark.parametrize("mode", ["engineer", "agent"])
async def test_copilot_offers_its_ask_tool_and_shows_its_tools_in_both_modes(tmp_path, monkeypatch, mode):
    copilot = pytest.importorskip("copilot")
    sessions: list[dict[str, Any]] = []

    class Client:
        def __init__(self, **_: Any) -> None:
            pass

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

        async def create_session(self, **config: Any) -> Any:
            sessions.append(config)
            raise test_agent_mode.Stop

    monkeypatch.setattr(copilot, "CopilotClient", Client)
    eng = engine(mode, "copilot", tmp_path)

    await eng.analyze_and_generate()

    (config,) = sessions
    assert [tool.name for tool in config["tools"]] == ["ask_user_question"]
    assert set(config["hooks"]) == {"on_pre_tool_use", "on_post_tool_use", "on_post_tool_use_failure"}
    assert ("mcp_servers" in config) == (mode == "agent")


def copilot_client(monkeypatch: pytest.MonkeyPatch, *, stop_raises: BaseException | None = None) -> list[dict[str, Any]]:
    copilot = pytest.importorskip("copilot")
    sessions: list[dict[str, Any]] = []

    class Session:
        session_id = "copilot-1"

        def __init__(self, config: dict[str, Any]) -> None:
            self.config = config
            self.handler: Any = None

        def on(self, handler: Any) -> None:
            self.handler = handler

        async def send(self, prompt: str) -> None:
            self.handler(SimpleNamespace(type="session.idle", data=None))

    class Client:
        def __init__(self, **_: Any) -> None:
            pass

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            if stop_raises is not None:
                raise stop_raises

        async def create_session(self, **config: Any) -> Any:
            sessions.append(config)
            return Session(config)

    monkeypatch.setattr(copilot, "CopilotClient", Client)
    return sessions


async def test_a_stop_while_copilot_shuts_down_keeps_the_finished_run(tmp_path, monkeypatch):
    copilot_client(monkeypatch, stop_raises=asyncio.CancelledError())
    eng = engineer("copilot", tmp_path)
    eng.ui = MagicMock()

    with pytest.raises(asyncio.CancelledError) as stop:
        await eng.analyze_and_generate()

    assert stop.value.partial_result["script_path"].endswith("api_client.py")  # type: ignore[attr-defined]


async def test_copilots_ask_tool_reaches_the_user(tmp_path, monkeypatch):
    sessions = copilot_client(monkeypatch)
    eng = engineer("copilot", tmp_path)
    eng.ui = MagicMock()
    eng._ask_user_questions = AsyncMock(return_value={"Which keyword?": "python"})
    await eng.analyze_and_generate()

    (ask,) = sessions[0]["tools"]
    answer = await ask.handler(SimpleNamespace(arguments={"questions": [{"question": "Which keyword?"}]}))
    assert "Which keyword?: python" in str(answer)


class OpenCodeServer:
    """The OpenCode HTTP API, as far as an agent run's browser server goes."""

    def __init__(self, registration: dict[str, Any]) -> None:
        self.registration = registration
        self.posted: list[str] = []

    def client(self) -> Any:
        server = self

        async def post(path: str, json: Any = None, **_: Any) -> Any:
            server.posted.append(path)
            body = server.registration if path == "/mcp" else True
            return MagicMock(status_code=200, json=lambda: body, raise_for_status=lambda: None)

        class Client:
            def __init__(self, **_: Any) -> None:
                pass

            async def __aenter__(self) -> Any:
                return SimpleNamespace(post=post, get=AsyncMock(side_effect=test_agent_mode.Stop), delete=AsyncMock())

            async def __aexit__(self, *exc: Any) -> bool:
                return False

        return Client


async def test_opencode_reports_a_browser_server_that_failed_to_start_and_disconnects_it(tmp_path, monkeypatch):
    eng = test_agent_mode.build("opencode", tmp_path, "auto")
    eng.opencode_ui = eng.ui = MagicMock()
    server = OpenCodeServer({"playwright-session1": {"status": "failed", "error": "npx exited with 1"}})
    monkeypatch.setattr("reverse_api.opencode_engineer.httpx.AsyncClient", server.client())
    monkeypatch.setattr(eng, "_prepare_server", AsyncMock(return_value=True))
    monkeypatch.setattr(eng, "_open_session", AsyncMock(return_value="session1"))

    assert await eng.analyze_and_generate() is None

    eng.ui.error.assert_called_once_with("Failed to register MCP server: failed: npx exited with 1")
    assert server.posted == ["/mcp", "/mcp/playwright-session1/disconnect"]


def test_ctrl_c_in_an_agent_json_run_is_announced_once_on_stderr(tmp_path, monkeypatch):
    import json

    from click.testing import CliRunner

    from reverse_api import cli
    from reverse_api.config import ConfigManager
    from reverse_api.session import SessionManager

    config = ConfigManager(tmp_path / "config.json")
    config.config.update({"sdk": "claude", "agent_provider": "auto", "real_time_sync": False})
    monkeypatch.setattr(cli, "config_manager", config)
    monkeypatch.setattr(cli, "session_manager", SessionManager(tmp_path / "history.json"))

    async def ctrl_c(self: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("reverse_api.auto_engineer.ClaudeAutoEngineer.analyze_and_generate", ctrl_c)

    result = CliRunner().invoke(cli.main, ["agent", "-p", "jobs", "--headless", "-o", str(tmp_path), "--json"])

    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 1 and json.loads(lines[0])["error_kind"] == "interrupted", result.output
    assert result.stderr.count("run aborted") == 1
