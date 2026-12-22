"""Tests for the Google Antigravity (Gemini) SDK backend using a mocked SDK."""

from __future__ import annotations

import asyncio
import sys
import types as pytypes
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from reverse_api.antigravity_engineer import (
    DEFAULT_ANTIGRAVITY_MODEL,
    INSTALL_HELP,
    AntigravityAutoEngineer,
    AntigravityEngineer,
    antigravity_check,
)
from reverse_api.sdks import SDKS


def _build_fake_ag(
    turns: list[dict[str, Any]],
    *,
    conversation_id: str = "conv-antigravity-12345678901234567890",
) -> tuple[pytypes.ModuleType, dict[str, Any]]:
    """Construct a fake ``google.antigravity`` module capturing config and replaying scripted turns."""
    captured: dict[str, Any] = {"configs": [], "messages": [], "policies": []}

    class _EnumVal:
        def __init__(self, value: str) -> None:
            self.value = value

    class BuiltinTools:
        VIEW_FILE = _EnumVal("view_file")
        CREATE_FILE = _EnumVal("create_file")
        EDIT_FILE = _EnumVal("edit_file")
        RUN_COMMAND = _EnumVal("run_command")

        @classmethod
        def minimal(cls) -> list[_EnumVal]:
            return [cls.RUN_COMMAND, cls.VIEW_FILE, cls.CREATE_FILE, cls.EDIT_FILE]

    class ThinkingLevel:
        def __init__(self, value: str) -> None:
            self.value = value

    class GeminiModelOptions:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class GeminiAPIEndpoint:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class ModelTarget:
        def __init__(self, *, name: str, endpoint: Any) -> None:
            self.name = name
            self.endpoint = endpoint

    class CapabilitiesConfig:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class RunCommandConfig:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class McpStdioServer:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.name = kwargs["name"]

    class Thought:
        def __init__(self, text: str) -> None:
            self.text = text

    class Text:
        def __init__(self, text: str) -> None:
            self.text = text

    class ToolCall:
        def __init__(self, name: str, args: dict[str, Any] | None = None) -> None:
            self.name = name
            self.args = args or {}

    class ToolResult:
        def __init__(self, name: str, result: str | None = None, error: str | None = None) -> None:
            self.name = name
            self.result = result
            self.error = error

    class AntigravityCancelledError(asyncio.CancelledError):
        pass

    class AntigravityExecutionError(Exception):
        pass

    class LocalAgentConfig:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            captured["configs"].append(kwargs)

    class _FakeResponse:
        def __init__(self, spec: dict[str, Any]) -> None:
            self._spec = spec
            self.usage_metadata = spec.get("usage")

        @property
        def chunks(self) -> Any:
            async def _gen() -> Any:
                for ch in self._spec.get("chunks", []):
                    if isinstance(ch, BaseException):
                        raise ch
                    yield ch

            return _gen()

    class Agent:
        def __init__(self, config: LocalAgentConfig) -> None:
            self.config = config
            self.conversation = SimpleNamespace(conversation_id=conversation_id)
            self._turn_idx = 0

        async def __aenter__(self) -> Agent:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def chat(self, message: str) -> _FakeResponse:
            captured["messages"].append(message)
            spec = turns[self._turn_idx]
            self._turn_idx += 1
            if "raise" in spec:
                raise spec["raise"]
            return _FakeResponse(spec)

    policy_mod = SimpleNamespace(
        allow_all=lambda: ("allow_all",),
    )
    types_mod = SimpleNamespace(
        Thought=Thought,
        Text=Text,
        ToolCall=ToolCall,
        ToolResult=ToolResult,
        RunCommandConfig=RunCommandConfig,
        McpStdioServer=McpStdioServer,
        AntigravityCancelledError=AntigravityCancelledError,
        AntigravityExecutionError=AntigravityExecutionError,
    )

    ag = pytypes.ModuleType("google.antigravity")
    ag.Agent = Agent  # type: ignore[attr-defined]
    ag.LocalAgentConfig = LocalAgentConfig  # type: ignore[attr-defined]
    ag.CapabilitiesConfig = CapabilitiesConfig  # type: ignore[attr-defined]
    ag.BuiltinTools = BuiltinTools  # type: ignore[attr-defined]
    ag.ThinkingLevel = ThinkingLevel  # type: ignore[attr-defined]
    ag.GeminiModelOptions = GeminiModelOptions  # type: ignore[attr-defined]
    ag.GeminiAPIEndpoint = GeminiAPIEndpoint  # type: ignore[attr-defined]
    ag.ModelTarget = ModelTarget  # type: ignore[attr-defined]
    ag.policy = policy_mod  # type: ignore[attr-defined]
    ag.types = types_mod  # type: ignore[attr-defined]
    return ag, captured


def _install_fake_ag(monkeypatch: pytest.MonkeyPatch, ag: pytypes.ModuleType) -> None:
    google_pkg = sys.modules.get("google") or pytypes.ModuleType("google")
    monkeypatch.setitem(sys.modules, "google", google_pkg)
    monkeypatch.setitem(sys.modules, "google.antigravity", ag)
    monkeypatch.setattr(google_pkg, "antigravity", ag, raising=False)


class TestAntigravityRegistrationAndCheck:
    def test_registered_in_sdks(self) -> None:
        assert "antigravity" in SDKS
        spec = SDKS["antigravity"]
        assert spec.default_model == DEFAULT_ANTIGRAVITY_MODEL
        assert spec.engineer_class() is AntigravityEngineer
        assert spec.agent_class() is AntigravityAutoEngineer

    def test_check_not_installed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("reverse_api.antigravity_engineer.antigravity_installed", lambda: False)
        res = antigravity_check()
        assert res["status"] == "error"
        assert INSTALL_HELP in res["message"]

    def test_check_installed_with_and_without_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("reverse_api.antigravity_engineer.antigravity_installed", lambda: True)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        warn = antigravity_check()
        assert warn["status"] == "warn"
        assert "GEMINI_API_KEY" in warn["message"]

        monkeypatch.setenv("GOOGLE_API_KEY", "test-key")  # the SDK reads only GEMINI_API_KEY
        assert antigravity_check()["status"] == "warn"

        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        ok = antigravity_check()
        assert ok == {"name": "sdk:antigravity", "status": "ok", "message": "GEMINI_API_KEY present"}


class TestAntigravityEngineer:
    async def test_missing_sdk_reports_install_help(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delitem(sys.modules, "google.antigravity", raising=False)
        real_import = __import__

        def blocked_import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "google.antigravity" or name.startswith("google.antigravity."):
                raise ImportError("no module named google.antigravity")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr("builtins.__import__", blocked_import)
        eng = AntigravityEngineer(
            run_id="run1",
            har_path=tmp_path / "har" / "run1" / "recording.har",
            prompt="fetch jobs",
            output_dir=str(tmp_path),
            interactive=False,
        )
        eng.ui = MagicMock()
        result = await eng.analyze_and_generate()
        assert result is None
        eng.ui.error.assert_called_once_with(INSTALL_HELP)

    async def test_streams_chunks_scopes_tools_and_records_usage(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        turns: list[dict[str, Any]] = []
        ag, captured = _build_fake_ag(turns)
        ag_types = ag.types  # type: ignore[attr-defined]
        turns.append(
            {
                "chunks": [
                    ag_types.Thought("inspecting har"),
                    ag_types.ToolCall("view_file", {"path": "recording.har"}),
                    ag_types.ToolResult("view_file", result="ok"),
                    ag_types.Text("Generated api_client.py"),
                ],
                "usage": SimpleNamespace(
                    prompt_token_count=1000,
                    candidates_token_count=500,
                    cached_content_token_count=200,
                    thoughts_token_count=100,
                ),
            }
        )
        _install_fake_ag(monkeypatch, ag)
        monkeypatch.setattr("reverse_api.antigravity_engineer.get_app_dir", lambda: tmp_path / "app")

        har_path = tmp_path / "runs" / "har" / "run1" / "recording.har"
        har_path.parent.mkdir(parents=True)
        har_path.write_text("{}", encoding="utf-8")

        events: list[dict[str, Any]] = []
        eng = AntigravityEngineer(
            run_id="run1",
            har_path=har_path,
            prompt="fetch jobs",
            antigravity_model="gemini-3-flash",
            antigravity_thinking_level="high",
            output_dir=str(tmp_path / "runs"),
            sdk="antigravity",
            interactive=False,
        )
        eng.ui = MagicMock()
        eng._json_event_sink = events.append

        result = await eng.analyze_and_generate()
        assert result is not None
        assert result["script_path"].endswith("api_client.py")
        assert result["usage"]["input_tokens"] == 800  # the 200 cached tokens are counted apart
        assert result["usage"]["output_tokens"] == 500
        assert result["usage"]["cache_read_tokens"] == 200
        assert result["usage"]["reasoning_tokens"] == 100
        assert result["usage"]["estimated_cost_usd"] > 0

        # Verify workspace & tool scoping and policies
        cfg = captured["configs"][0]
        assert cfg["workspaces"] == [str((tmp_path / "runs").resolve())]
        assert "capabilities" not in cfg
        assert cfg["policies"] == [("allow_all",)]
        assert cfg["model"].name == "gemini-3-flash"
        assert cfg["model"].endpoint.kwargs["options"].kwargs["thinking_level"].value == "high"

        # Verify streamed events and session recording
        assert eng.sdk_session_id == "conv-antigravity-12345678901234567890"
        eng.ui.tool_start.assert_called_once_with("view_file", {"path": "recording.har"})
        eng.ui.tool_result.assert_called_once_with("view_file", is_error=False, output="ok")
        eng.ui.stream_thinking.assert_called_once_with("inspecting har")
        eng.ui.stream_text.assert_called_once_with("Generated api_client.py")

    async def test_follow_up_failure_preserves_first_turn_result(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        turns: list[dict[str, Any]] = []
        ag, _ = _build_fake_ag(turns)
        ag_types = ag.types  # type: ignore[attr-defined]
        turns.extend(
            [
                {"chunks": [ag_types.Text("first done")], "usage": None},
                {"raise": ag_types.AntigravityExecutionError("quota exhausted")},
            ]
        )
        _install_fake_ag(monkeypatch, ag)
        monkeypatch.setattr("reverse_api.antigravity_engineer.get_app_dir", lambda: tmp_path / "app")

        har_path = tmp_path / "runs" / "har" / "run1" / "recording.har"
        har_path.parent.mkdir(parents=True)
        har_path.write_text("{}", encoding="utf-8")

        eng = AntigravityEngineer(
            run_id="run1",
            har_path=har_path,
            prompt="fetch jobs",
            output_dir=str(tmp_path / "runs"),
            sdk="antigravity",
            interactive=True,
        )
        eng.ui = MagicMock()
        eng._prompt_follow_up = AsyncMock(side_effect=["add retries", None])  # type: ignore[method-assign]

        result = await eng.analyze_and_generate()
        assert result is not None
        assert result["script_path"].endswith("api_client.py")
        eng.ui.error.assert_called_once_with("quota exhausted")

    async def test_auto_engineer_attaches_browser_mcp_server(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ag, captured = _build_fake_ag([{"chunks": [], "usage": None}])
        _install_fake_ag(monkeypatch, ag)
        monkeypatch.setattr("reverse_api.antigravity_engineer.get_app_dir", lambda: tmp_path / "app")
        monkeypatch.setattr(
            "reverse_api.agent_mode.node_packages.node_command",
            lambda pkg, args: ["node", "mcp.js", *args],
        )

        eng = AntigravityAutoEngineer(
            run_id="run2",
            prompt="capture jobs api",
            output_dir=str(tmp_path / "runs"),
            agent_provider="auto",
            headless=True,
            sdk="antigravity",
            interactive=False,
        )
        eng.ui = MagicMock()
        result = await eng.analyze_and_generate()
        assert result is not None
        cfg = captured["configs"][0]
        assert len(cfg["mcp_servers"]) == 1
        server = cfg["mcp_servers"][0]
        assert server.name == "playwright"
        assert server.kwargs["command"] == "node"
        assert cfg["policies"] == [("allow_all",)]


def test_check_on_a_base_install_without_the_google_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_google(name: str) -> None:
        raise ModuleNotFoundError("No module named 'google'")

    monkeypatch.setattr("reverse_api.antigravity_engineer.importlib.util.find_spec", no_google)
    assert antigravity_check()["status"] == "error"


def test_a_model_without_a_known_price_costs_nothing(tmp_path: Path) -> None:
    eng = AntigravityEngineer(run_id="r", har_path=tmp_path / "recording.har", prompt="p", output_dir=str(tmp_path), interactive=False)
    eng._accumulate_usage(SimpleNamespace(prompt_token_count=1000, candidates_token_count=500))
    assert eng.usage_metadata["estimated_cost_usd"] == 0


async def test_the_real_sdk_builds_the_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ag = pytest.importorskip("google.antigravity")

    def started(config: Any) -> Any:
        raise RuntimeError("agent started")

    monkeypatch.setattr(ag, "Agent", started)  # the config is built before the harness would start
    monkeypatch.setattr("reverse_api.antigravity_engineer.get_app_dir", lambda: tmp_path / "app")
    eng = AntigravityEngineer(run_id="r", har_path=tmp_path / "recording.har", prompt="p", output_dir=str(tmp_path), interactive=False)
    eng.ui = MagicMock()
    await eng.analyze_and_generate()
    eng.ui.error.assert_called_once_with("agent started")
