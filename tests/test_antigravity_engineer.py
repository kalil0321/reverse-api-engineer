"""The Google Antigravity SDK backend, on a fake SDK shaped as google-antigravity 0.1.24 behaves: tool results come
through the post_tool_call hook, a turn can stop with a stop reason, and the conversation knows when it is idle."""

from __future__ import annotations

import asyncio
import sys
import types as pytypes
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from reverse_api.engines.antigravity.agent import AntigravityAutoEngineer
from reverse_api.engines.antigravity.engineer import (
    COMPACTION_TOKENS,
    DEFAULT_ANTIGRAVITY_MODEL,
    INSTALL_HELP,
    AntigravityEngineer,
    antigravity_check,
)
from reverse_api.engines.pricing import calculate_cost, get_model_pricing
from reverse_api.engines.registry import SDKS
from reverse_api.repl.settings import SUGGESTIONS

CONVERSATION = "conv-antigravity-12345678901234567890"


class StopReason:
    UNSPECIFIED = SimpleNamespace(value="UNSPECIFIED")
    QUOTA_EXHAUSTED = SimpleNamespace(value="QUOTA_EXHAUSTED")


class Thought:
    def __init__(self, text: str) -> None:
        self.text = text


class Text:
    def __init__(self, text: str) -> None:
        self.text = text


class ToolCall:
    def __init__(self, name: str, args: dict[str, Any] | None = None) -> None:
        self.name, self.args = name, args or {}


def tool_result(name: str, result: str | None = None, error: str | None = None) -> tuple[str, Any]:
    """A tool the harness ran: the fake hands it to the registered post_tool_call hook, as the SDK does."""
    return ("result", SimpleNamespace(name=name, result=result, error=error))


class AntigravityExecutionError(Exception):
    pass


class AntigravityConnectionError(Exception):
    pass


def build_fake_ag(turns: list[dict[str, Any]]) -> tuple[pytypes.ModuleType, dict[str, Any]]:
    captured: dict[str, Any] = {"configs": [], "messages": [], "hooks": []}

    class _Value:
        def __init__(self, value: str) -> None:
            self.value = value

    class LocalAgentConfig:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            captured["configs"].append(kwargs)

    class Response:
        def __init__(self, spec: dict[str, Any]) -> None:
            self.spec = spec
            self.usage_metadata = spec.get("usage")
            self.stop_reason = spec.get("stop", StopReason.UNSPECIFIED)

        @property
        def chunks(self) -> Any:
            async def stream() -> Any:
                for item in self.spec.get("chunks", []):
                    if isinstance(item, BaseException):
                        raise item
                    if isinstance(item, tuple) and item[0] == "result":
                        for hook in captured["hooks"]:
                            hook(item[1])
                        continue
                    if callable(item):
                        item()
                        continue
                    yield item

            return stream()

    class Agent:
        def __init__(self, config: LocalAgentConfig) -> None:
            self.config = config
            self.turn = 0
            self.conversation = SimpleNamespace(is_idle=True)
            self.exit_error: BaseException | None = None

        @property
        def conversation_id(self) -> str:
            return CONVERSATION

        async def __aenter__(self) -> Agent:
            return self

        async def __aexit__(self, *args: Any) -> None:
            if self.exit_error is not None:
                raise self.exit_error

        async def chat(self, message: str) -> Response:
            captured["messages"].append(message)
            spec = turns[self.turn]
            self.turn += 1
            if "raise" in spec:
                raise spec["raise"]
            self.conversation.is_idle = spec.get("idle", True)
            self.exit_error = spec.get("exit_error")
            return Response(spec)

    def post_tool_call(func: Any) -> Any:
        captured["hooks"].append(func)
        return ("post_tool_call", func)

    ag = pytypes.ModuleType("google.antigravity")
    ag.Agent = Agent  # type: ignore[attr-defined]
    ag.LocalAgentConfig = LocalAgentConfig  # type: ignore[attr-defined]
    ag.ThinkingLevel = _Value  # type: ignore[attr-defined]
    ag.GeminiModelOptions = lambda **kwargs: SimpleNamespace(kwargs=kwargs)  # type: ignore[attr-defined]
    ag.GeminiAPIEndpoint = lambda **kwargs: SimpleNamespace(kwargs=kwargs)  # type: ignore[attr-defined]
    ag.ModelTarget = lambda *, name, endpoint: SimpleNamespace(name=name, endpoint=endpoint)  # type: ignore[attr-defined]
    ag.policy = SimpleNamespace(allow_all=lambda: ("allow_all",))  # type: ignore[attr-defined]
    ag.hooks = SimpleNamespace(  # type: ignore[attr-defined]
        post_tool_call=post_tool_call,
        pre_tool_call_decide=lambda fn: ("pre_tool_call_decide", fn),
        on_tool_error=lambda fn: ("on_tool_error", fn),
    )
    ag.types = SimpleNamespace(  # type: ignore[attr-defined]
        Thought=Thought,
        Text=Text,
        ToolCall=ToolCall,
        HookResult=SimpleNamespace,
        StopReason=StopReason,
        McpStdioServer=lambda **kwargs: SimpleNamespace(kwargs=kwargs, name=kwargs["name"]),
        CompactionConfig=lambda **kwargs: SimpleNamespace(kwargs=kwargs),
        ModelAPIRetryConfig=lambda **kwargs: SimpleNamespace(kwargs=kwargs),
        RetryConfig=lambda **kwargs: SimpleNamespace(kwargs=kwargs),
        AntigravityCancelledError=asyncio.CancelledError,
        AntigravityExecutionError=AntigravityExecutionError,
        AntigravityConnectionError=AntigravityConnectionError,
    )
    return ag, captured


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    def install(turns: list[dict[str, Any]]) -> dict[str, Any]:
        ag, captured = build_fake_ag(turns)
        google_pkg = sys.modules.get("google") or pytypes.ModuleType("google")
        monkeypatch.setitem(sys.modules, "google", google_pkg)
        monkeypatch.setitem(sys.modules, "google.antigravity", ag)
        monkeypatch.setitem(sys.modules, "google.antigravity.policy", ag.policy)  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "google.antigravity.hooks", ag.hooks)  # type: ignore[attr-defined]
        monkeypatch.setattr(google_pkg, "antigravity", ag, raising=False)
        monkeypatch.setattr("reverse_api.engines.antigravity.engineer.get_app_dir", lambda: tmp_path / "app")
        return captured

    return install


def engineer(tmp_path: Path, *, client: bool = True, **kwargs: Any) -> AntigravityEngineer:
    har = tmp_path / "runs" / "har" / "run1" / "recording.har"
    har.parent.mkdir(parents=True, exist_ok=True)
    har.write_text("{}", encoding="utf-8")
    eng = AntigravityEngineer(run_id="run1", har_path=har, prompt="fetch jobs", output_dir=str(tmp_path / "runs"), sdk="antigravity", **{
        "interactive": False, **kwargs
    })
    eng.ui = MagicMock()
    if client:
        write_client(eng)
    return eng


def write_client(eng: AntigravityEngineer) -> Path:
    path = eng.scripts_dir / eng._get_client_filename()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# client\n")
    return path


def usage(prompt: int = 1000, out: int = 500, cached: int = 200, thoughts: int = 100) -> Any:
    return SimpleNamespace(prompt_token_count=prompt, candidates_token_count=out, cached_content_token_count=cached, thoughts_token_count=thoughts)


class TestRegistrationAndCheck:
    def test_registered_beside_agy(self) -> None:
        spec = SDKS["antigravity"]
        assert spec.default_model == DEFAULT_ANTIGRAVITY_MODEL
        assert spec.engineer_class() is AntigravityEngineer and spec.agent_class() is AntigravityAutoEngineer
        assert SDKS["agy"].agent == "agy.agent:AgyAutoEngineer"  # the sign-in backend drives the browser too

    def test_an_empty_model_setting_keeps_the_default(self) -> None:
        assert SDKS["antigravity"].model_for_engineer({"antigravity_model": ""}, None, None) == DEFAULT_ANTIGRAVITY_MODEL

    def test_check_not_installed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("reverse_api.engines.antigravity.engineer.antigravity_installed", lambda: False)
        res = antigravity_check()
        assert res["status"] == "error" and INSTALL_HELP in res["message"]

    def test_check_with_and_without_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("reverse_api.engines.antigravity.engineer.antigravity_installed", lambda: True)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.setenv("GOOGLE_API_KEY", "test-key")  # the SDK reads only GEMINI_API_KEY
        warn = antigravity_check()
        assert warn["status"] == "warn" and "GEMINI_API_KEY" in warn["message"] and "agy" in warn["message"]
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        assert antigravity_check() == {"name": "sdk:antigravity", "status": "ok", "message": "GEMINI_API_KEY present"}

    def test_check_on_a_base_install_without_the_google_namespace(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def no_google(name: str) -> None:
            raise ModuleNotFoundError("No module named 'google'")

        monkeypatch.setattr("reverse_api.engines.antigravity.engineer.importlib.util.find_spec", no_google)
        assert antigravity_check()["status"] == "error"


async def test_missing_sdk_reports_install_help(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, "google.antigravity", raising=False)
    real_import = __import__

    def blocked_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "google.antigravity" or name.startswith("google.antigravity."):
            raise ImportError("no module named google.antigravity")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", blocked_import)
    eng = engineer(tmp_path)
    assert await eng.analyze_and_generate() is None
    eng.ui.error.assert_called_once_with(INSTALL_HELP)


async def test_a_turn_streams_settles_its_blocks_reports_tools_and_counts_usage(tmp_path: Path, fake: Any) -> None:
    captured = fake([{
        "chunks": [
            Thought("inspecting "), Thought("the har"),
            ToolCall("view_file", {"path": "recording.har"}),
            tool_result("view_file", result="ok"),
            Text("Generated api_client.py"),
        ],
        "usage": usage(),
    }])
    eng = engineer(tmp_path, antigravity_model="gemini-3-flash", antigravity_thinking_level="high")
    result = await eng.analyze_and_generate()

    assert result is not None and result["script_path"].endswith("api_client.py")
    spent = result["usage"]
    assert (spent["input_tokens"], spent["cache_read_tokens"], spent["output_tokens"], spent["reasoning_tokens"]) == (800, 200, 500, 100)
    expected = calculate_cost(model_id="gemini-3-flash", input_tokens=800, output_tokens=500, cache_read_tokens=200, reasoning_tokens=100)
    assert expected > 0 and spent["estimated_cost_usd"] == pytest.approx(round(expected, 6))

    cfg = captured["configs"][0]
    assert cfg["vertex"] is False  # a Gemini API key run never goes to Vertex
    assert cfg["policies"] == [("allow_all",)] and len(cfg["hooks"]) == 1
    assert cfg["model"].name == "gemini-3-flash" and cfg["model"].endpoint.kwargs["options"].kwargs["thinking_level"].value == "high"
    assert cfg["workspaces"] == [str((tmp_path / "runs").resolve())]

    assert eng.sdk_session_id == CONVERSATION
    eng.ui.tool_start.assert_called_once_with("view_file", {"path": "recording.har"})
    eng.ui.tool_result.assert_called_once_with("view_file", is_error=False, output="ok")
    # The reasoning settles before the tool runs, and the text after it is its own block.
    eng.ui.thinking_note.assert_called_once_with("inspecting the har")
    eng.ui.thinking.assert_called_once_with("Generated api_client.py")
    order = [c[0] for c in eng.ui.method_calls if c[0] in ("thinking_note", "tool_start", "thinking")]
    assert order == ["thinking_note", "tool_start", "thinking"]


@pytest.mark.parametrize(
    "spec",
    [
        {"chunks": [Text("partial")], "stop": StopReason.QUOTA_EXHAUSTED},
        {"chunks": [Text("partial")], "idle": False},
    ],
    ids=["quota", "stream closed early"],
)
async def test_an_unfinished_turn_is_a_failure(tmp_path: Path, fake: Any, spec: dict[str, Any]) -> None:
    fake([spec])
    eng = engineer(tmp_path)  # a client from an earlier run must not make it pass
    assert await eng.analyze_and_generate() is None
    eng.ui.success.assert_not_called()


async def test_a_turn_that_writes_no_client_is_a_failure(tmp_path: Path, fake: Any) -> None:
    fake([{"chunks": [Text("done")]}])
    eng = engineer(tmp_path, client=False)
    assert await eng.analyze_and_generate() is None
    eng.ui.success.assert_not_called()
    assert "without writing api_client.py" in eng.ui.error.call_args.args[0]


async def test_a_fresh_run_does_not_pass_off_an_old_client(tmp_path: Path, fake: Any) -> None:
    fake([{"chunks": [Text("Which field do you want?")]}])
    eng = engineer(tmp_path, is_fresh=True)
    assert await eng.analyze_and_generate() is None
    assert "without rewriting" in eng.ui.error.call_args.args[0]


async def test_a_failed_follow_up_keeps_the_client_and_its_cost_and_offers_another(tmp_path: Path, fake: Any) -> None:
    fake([
        {"chunks": [Text("first done")], "usage": usage(prompt=1000, out=500, cached=0, thoughts=0)},
        {"chunks": [Text("half"), AntigravityExecutionError("harness hiccup")], "usage": usage(prompt=1000, out=500, cached=0, thoughts=0)},
        {"chunks": [Text("third done")], "usage": None},
    ])
    eng = engineer(tmp_path, interactive=True)
    eng._prompt_follow_up = AsyncMock(side_effect=["add retries", "try again", None])  # type: ignore[method-assign]
    result = await eng.analyze_and_generate()

    assert result is not None and result["script_path"].endswith("api_client.py")
    assert result["usage"]["input_tokens"] == 2000  # the failed turn spent too
    assert eng._prompt_follow_up.await_count == 3  # the user could try again after the failure
    eng.ui.error.assert_called_once_with("harness hiccup")


async def test_an_interrupt_stands_when_the_harness_fails_while_shutting_down(tmp_path: Path, fake: Any) -> None:
    def interrupt() -> None:
        raise asyncio.CancelledError

    fake([
        {"chunks": [Text("first done")], "usage": usage()},
        {"chunks": [ToolCall("run_command"), interrupt], "usage": usage(), "exit_error": AntigravityExecutionError("exit -15")},
    ])
    eng = engineer(tmp_path, interactive=True)
    eng._prompt_follow_up = AsyncMock(side_effect=["more"])  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError) as stopped:
        await eng.analyze_and_generate()
    partial = stopped.value.partial_result  # type: ignore[attr-defined]
    assert partial["script_path"].endswith("api_client.py") and partial["usage"]["input_tokens"] == 1600


async def test_an_interrupted_first_turn_keeps_its_session(tmp_path: Path, fake: Any) -> None:
    def interrupt() -> None:
        raise asyncio.CancelledError

    fake([{"chunks": [ToolCall("view_file"), interrupt]}])
    eng = engineer(tmp_path)
    with pytest.raises(asyncio.CancelledError):
        await eng.analyze_and_generate()
    assert eng.sdk_session_id == CONVERSATION  # resumable, although no turn finished


async def test_auto_engineer_attaches_the_browser_mcp_server(tmp_path: Path, fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    captured = fake([{"chunks": []}])
    monkeypatch.setattr("reverse_api.engines.agent.node.node_command", lambda pkg, args: ["node", "mcp.js", *args])
    eng = AntigravityAutoEngineer(
        run_id="run2", prompt="capture jobs api", output_dir=str(tmp_path / "runs"),
        agent_provider="auto", headless=True, sdk="antigravity", interactive=False,
    )
    eng.ui = MagicMock()
    await eng.analyze_and_generate()
    [server] = captured["configs"][0]["mcp_servers"]
    assert server.name == "playwright" and server.kwargs["command"] == "node"


@pytest.mark.parametrize(("model", "cost"), [(None, 1.3125), ("gemini-4-hydrogen", 1.3125), ("gemini-4-neon", 2.625), ("gemini-4-carbon", 3.5)])
def test_gemini_4_runs_cost_the_list_price(tmp_path: Path, model: str | None, cost: float) -> None:
    eng = engineer(tmp_path, **({"antigravity_model": model} if model else {}))
    eng._accumulate_usage(usage(prompt=2_000_000, cached=1_500_000, out=40_000, thoughts=20_000))
    assert eng.usage_metadata["estimated_cost_usd"] == cost


def test_every_suggested_model_has_a_price() -> None:
    assert [model for model, _, _ in SUGGESTIONS["antigravity_model"] if get_model_pricing(model) is None] == []


def test_a_model_without_a_known_price_costs_nothing(tmp_path: Path) -> None:
    eng = engineer(tmp_path, antigravity_model="gemini-unlisted")
    eng._accumulate_usage(SimpleNamespace(prompt_token_count=1000, candidates_token_count=500))
    assert eng.usage_metadata["estimated_cost_usd"] == 0


async def test_the_real_sdk_takes_the_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ag = pytest.importorskip("google.antigravity")
    from google.antigravity.hooks.hooks import PostToolCallHook

    seen: list[Any] = []

    def started(config: Any) -> Any:
        seen.append(config)
        raise RuntimeError("agent started")

    monkeypatch.setattr(ag, "Agent", started)  # the config is built before the harness would start
    monkeypatch.setattr("reverse_api.engines.antigravity.engineer.get_app_dir", lambda: tmp_path / "app")
    eng = AntigravityEngineer(run_id="r", har_path=tmp_path / "recording.har", prompt="p", output_dir=str(tmp_path), interactive=False)
    eng.ui = MagicMock()
    await eng.analyze_and_generate()
    [config] = seen
    assert isinstance(config, ag.LocalAgentConfig) and config.vertex is False
    assert [type(h).__mro__[1] for h in config.hooks] == [PostToolCallHook]
    assert config.system_instructions and config.workspaces


async def test_blocks_open_with_real_text_and_settle_in_order(tmp_path: Path, fake: Any) -> None:
    fake([{"chunks": [Text("\n"), Thought("plan"), Text("I will "), Text("read it"), ToolCall("view_file"), Text("done")]}])
    eng = engineer(tmp_path)
    await eng.analyze_and_generate()
    calls = [(c[0], c[1][0] if c[1] else None) for c in eng.ui.method_calls if c[0] in (
        "stream_text", "stream_thinking", "thinking", "thinking_note", "tool_start")]
    # The line break alone opens nothing; each kind of block settles before the next one or a tool.
    assert calls == [
        ("stream_thinking", "plan"), ("thinking_note", "plan"),
        ("stream_text", "I will "), ("stream_text", "read it"), ("thinking", "I will read it"),
        ("tool_start", "view_file"),
        ("stream_text", "done"), ("thinking", "done"),
    ]


async def test_a_run_that_ends_on_a_failed_follow_up_returns_what_that_turn_spent(tmp_path: Path, fake: Any) -> None:
    fake([
        {"chunks": [Text("first done")], "usage": usage(prompt=1000, out=500, cached=0, thoughts=0)},
        {"chunks": [AntigravityExecutionError("harness hiccup")], "usage": usage(prompt=1000, out=500, cached=0, thoughts=0)},
    ])
    eng = engineer(tmp_path, interactive=True)
    eng._prompt_follow_up = AsyncMock(side_effect=["add retries", None])  # type: ignore[method-assign]
    result = await eng.analyze_and_generate()
    assert result is not None and result["usage"]["input_tokens"] == 2000


async def test_a_lost_connection_ends_the_conversation_with_the_client_it_has(tmp_path: Path, fake: Any) -> None:
    fake([
        {"chunks": [Text("first done")], "usage": usage()},
        {"chunks": [Text("half"), AntigravityExecutionError("stream dropped")], "idle": False},
    ])
    eng = engineer(tmp_path, interactive=True)
    eng._prompt_follow_up = AsyncMock(side_effect=["add retries", "again"])  # type: ignore[method-assign]
    result = await eng.analyze_and_generate()
    assert result is not None and result["script_path"].endswith("api_client.py")
    assert eng._prompt_follow_up.await_count == 1  # no message is sent to a conversation that cannot answer


async def test_a_harness_that_fails_to_shut_down_fails_the_run(tmp_path: Path, fake: Any) -> None:
    fake([{"chunks": [Text("done")], "exit_error": AntigravityExecutionError("harness exited with code 1")}])
    eng = engineer(tmp_path)
    assert await eng.analyze_and_generate() is None
    eng.ui.error.assert_called_with("harness exited with code 1")


async def test_the_session_is_recorded_while_the_first_turn_runs(tmp_path: Path, fake: Any) -> None:
    seen: list[str | None] = []
    fake([{"chunks": [ToolCall("view_file"), lambda: seen.append(eng.sdk_session_id)]}])
    eng = engineer(tmp_path)
    await eng.analyze_and_generate()
    assert seen == [CONVERSATION]


async def test_a_tool_result_comes_through_the_sdks_own_hook_runner(tmp_path: Path) -> None:
    pytest.importorskip("google.antigravity")
    from google.antigravity import types as ag_types
    from google.antigravity.hooks.hook_runner import HookRunner
    from google.antigravity.hooks.hooks import OperationContext, SessionContext, TurnContext

    eng = engineer(tmp_path)
    runner = HookRunner(hooks=[eng._tool_result_hook()])
    context = OperationContext(TurnContext(SessionContext()))
    await runner.dispatch_post_tool_call(context, ag_types.ToolResult(name=ag_types.BuiltinTools.RUN_COMMAND, result="exit 0"))
    await runner.dispatch_post_tool_call(context, ag_types.ToolResult(name="view_file", error="no such file"))
    assert eng.ui.tool_result.call_args_list == [
        (("run_command",), {"is_error": False, "output": "exit 0"}),
        (("view_file",), {"is_error": True, "output": "no such file"}),
    ]


async def test_a_connection_error_ends_the_conversation_even_when_it_looks_idle(tmp_path: Path, fake: Any) -> None:
    fake([{"chunks": [Text("first done")], "usage": usage()}, {"chunks": [AntigravityConnectionError("harness gone")], "idle": True}])
    eng = engineer(tmp_path, interactive=True)
    eng._prompt_follow_up = AsyncMock(side_effect=["add retries", "again"])  # type: ignore[method-assign]
    assert (await eng.analyze_and_generate()) is not None
    assert eng._prompt_follow_up.await_count == 1


async def test_a_tool_named_by_an_enum_is_shown_by_its_value(tmp_path: Path, fake: Any) -> None:
    import enum

    class Tool(enum.Enum):  # a plain enum: its str() is "Tool.RUN", not its value
        RUN = "run_command"

    captured = fake([])
    eng = engineer(tmp_path)
    eng._tool_result_hook()
    [hook] = captured["hooks"]
    hook(SimpleNamespace(name=Tool.RUN, result="ok", error=None))
    eng.ui.tool_result.assert_called_once_with("run_command", is_error=False, output="ok")


async def test_config_sets_compaction_and_retry(tmp_path: Path, fake: Any) -> None:
    captured = fake([{"chunks": [Text("done")]}])
    eng = engineer(tmp_path)
    assert (await eng.analyze_and_generate()) is not None
    config = captured["configs"][0]
    assert config["compaction_config"].kwargs["token_threshold"] == COMPACTION_TOKENS
    api_retry = config["retry_config"].kwargs["api_retry"].kwargs
    assert api_retry["max_retries"] == 5
    assert api_retry["initial_sleep_duration_ms"] == 10_000
    assert api_retry["exponential_multiplier"] == 2.0
