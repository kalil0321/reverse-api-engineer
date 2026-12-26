"""Agent mode on every SDK, read where each SDK hands the browser to its runtime."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from reverse_api.browser import agentbrowser as agent_browser
from reverse_api.browser.chrome import CHROME_DEVTOOLS_MCP_PACKAGE
from reverse_api.cli import runs as cli_runs
from reverse_api.config import PLAYWRIGHT_MCP_PACKAGE
from reverse_api.runs import context

SDKS = ["claude", "opencode", "copilot", "cursor", "codex"]


class Stop(Exception):
    """Ends the run once the runtime has what it was given."""


def build(sdk: str, tmp_path: Path, provider: str) -> Any:
    common: dict[str, Any] = {
        "run_id": "run1",
        "prompt": "the jobs api",
        "output_dir": str(tmp_path),
        "agent_provider": provider,
        "headless": True,
        "interactive": False,
        "sdk": sdk,
    }
    if sdk == "claude":
        from reverse_api.engines.claude.agent import ClaudeAutoEngineer

        return ClaudeAutoEngineer(model="claude-sonnet-4-6", **common)
    if sdk == "opencode":
        from reverse_api.engines.opencode.agent import OpenCodeAutoEngineer

        return OpenCodeAutoEngineer(opencode_provider="anthropic", opencode_model="claude-opus-4-6", **common)
    if sdk == "copilot":
        from reverse_api.engines.copilot.agent import CopilotAutoEngineer

        return CopilotAutoEngineer(copilot_model="gpt-5", **common)
    if sdk == "cursor":
        from reverse_api.engines.cursor.agent import CursorAutoEngineer

        return CursorAutoEngineer(cursor_model="composer-2.5", **common)
    from reverse_api.engines.codex.agent import CodexAutoEngineer

    return CodexAutoEngineer(**common)


class Runtime:
    """Stands in for one SDK's runtime.

    ``started`` is set once the runtime is created. ``servers`` stays None until the SDK hands over its
    configuration, then holds the browser servers in it by name, as command lines.
    """

    def __init__(self, sdk: str, eng: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        self.started = False
        self.servers: dict[str, list[str]] | None = None
        getattr(self, f"_{sdk}")(eng, monkeypatch)

    def _receive(self, servers: dict[str, Any]) -> None:
        self.started = True
        self.servers = {name: [s["command"], *s["args"]] for name, s in servers.items() if name != "verification"}

    def _claude(self, eng: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        runtime = self

        class Client:
            def __init__(self, options: Any) -> None:
                runtime._receive(options.mcp_servers)

            async def __aenter__(self) -> Any:
                raise Stop

            async def __aexit__(self, *exc: Any) -> bool:
                return False

        monkeypatch.setattr("reverse_api.engines.claude.engineer.ClaudeSDKClient", Client)

    def _opencode(self, eng: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        import httpx2 as httpx

        from tests.fake_opencode import FakeOpenCode

        runtime = self
        fake = FakeOpenCode()
        answer = fake.handle

        async def handle(request: httpx.Request) -> httpx.Response:
            method, path = request.method, request.url.path
            if method == "POST" and path == "/api/session":
                runtime.started = True
            elif method == "PUT" and path.startswith("/api/experimental/mcp/"):
                # One registration per run: the server's name, then the run.
                name, run = path.rsplit("/", 1)[1].rsplit("-", 1)
                assert run == "run1"
                config = json.loads(request.content)["config"]
                runtime._receive({name: {"command": config["command"][0], "args": config["command"][1:]}})
            elif method == "POST" and path.endswith("/prompt"):
                if runtime.servers is None:
                    runtime.servers = {}  # no browser server was registered
                raise Stop
            return await answer(request)

        fake.transport = httpx.MockTransport(handle)
        fake.install(monkeypatch)

    def _copilot(self, eng: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        copilot = pytest.importorskip("copilot")
        runtime = self

        class Client:
            def __init__(self, **_: Any) -> None:
                runtime.started = True

            async def start(self) -> None:
                pass

            async def stop(self) -> None:
                pass

            async def create_session(self, **config: Any) -> Any:
                runtime._receive(config.get("mcp_servers", {}))  # none at all when the run has no browser server
                raise Stop

        monkeypatch.setattr(copilot, "CopilotClient", Client)

    def _cursor(self, eng: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        async def one_turn(prompt: str, *, mcp_servers: dict[str, Any] | None, resume_agent_id: str | None) -> dict[str, Any]:
            self._receive(mcp_servers or {})
            return {"error": "stop"}

        monkeypatch.setenv("CURSOR_API_KEY", "test-key")
        monkeypatch.setattr("reverse_api.engines.cursor.engineer.ensure_cursor_bridge_deps", lambda: None)
        monkeypatch.setattr(eng, "_one_turn", one_turn)

    def _codex(self, eng: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        openai_codex = pytest.importorskip("openai_codex")
        from reverse_api.engines.codex import engineer as codex_engineer

        runtime = self

        class Codex:
            def __init__(self, config: Any) -> None:
                runtime.started = True

            async def __aenter__(self) -> Any:
                return self

            async def __aexit__(self, *exc: Any) -> bool:
                return False

            async def close(self) -> None:
                pass

            async def account(self) -> Any:
                return SimpleNamespace(account="account")

            async def thread_start(self, **options: Any) -> Any:
                runtime._receive(options["config"]["mcp_servers"])
                raise Stop

        monkeypatch.setattr(openai_codex, "AsyncCodex", Codex)
        monkeypatch.setattr(codex_engineer, "codex_config", lambda *_given: None)


def agent_browser_installed(monkeypatch: pytest.MonkeyPatch, installed: bool) -> None:
    """agent-browser on PATH and working, or no node at all: setup then fails before any install."""
    monkeypatch.setattr(agent_browser.shutil, "which", lambda name: f"/usr/bin/{name}" if installed else None)
    monkeypatch.setattr(agent_browser, "_probe_help_argv", lambda argv: None)
    monkeypatch.setattr(agent_browser, "_SHELL_INVOKER", None)


@pytest.mark.parametrize("sdk", SDKS)
@pytest.mark.parametrize("provider", ["auto", "chrome-mcp"])
async def test_every_sdk_starts_the_same_browser_server(tmp_path, monkeypatch, sdk, provider):
    eng = build(sdk, tmp_path, provider)
    runtime = Runtime(sdk, eng, monkeypatch)

    assert await eng.analyze_and_generate() is None

    if provider == "chrome-mcp":
        expected = {
            "chrome-devtools": [
                "npx", "-y", "--ignore-scripts", CHROME_DEVTOOLS_MCP_PACKAGE, "--no-usage-statistics", "--headless", "--isolated",
            ],
        }
    else:
        har_root = str(tmp_path / "har")
        expected = {
            "playwright": [
                "npx", "-y", "--ignore-scripts", PLAYWRIGHT_MCP_PACKAGE,
                "run-mcp-server", "--run-id", "run1", "--save-har-path", har_root, "--headless",
            ],
        }
    assert runtime.servers == expected
    assert eng.har_path == tmp_path / "har" / "run1" / "recording.har"


@pytest.mark.parametrize("sdk", SDKS)
async def test_agent_browser_runs_without_a_browser_server(tmp_path, monkeypatch, sdk):
    agent_browser_installed(monkeypatch, True)
    eng = build(sdk, tmp_path, "agent-browser")
    runtime = Runtime(sdk, eng, monkeypatch)

    await eng.analyze_and_generate()

    assert runtime.servers == {}


@pytest.mark.parametrize("sdk", SDKS)
async def test_agent_browser_setup_failing_stops_the_run_before_the_runtime_starts(tmp_path, monkeypatch, sdk):
    agent_browser_installed(monkeypatch, False)
    eng = build(sdk, tmp_path, "agent-browser")
    runtime = Runtime(sdk, eng, monkeypatch)
    eng.ui = MagicMock()
    if hasattr(eng, "opencode_ui"):
        eng.opencode_ui = eng.ui

    assert await eng.analyze_and_generate() is None

    assert not runtime.started
    error = "node not found in PATH (needed to install/run agent-browser)."
    eng.ui.error.assert_called_once_with(error)
    assert [m["content"] for m in eng.message_store.load() if m["type"] == "error"] == [error]


def test_a_third_argument_is_not_taken_for_the_output_folder(tmp_path, monkeypatch):
    from reverse_api.engines.claude.agent import ClaudeAutoEngineer

    monkeypatch.chdir(tmp_path)  # were it taken, its folders would land here
    with pytest.raises(TypeError):
        ClaudeAutoEngineer("run1", "the jobs api", "claude-sonnet-4-6")  # type: ignore[misc]


class TestCopilotAgentRun:
    """A Copilot agent run through the CLI, with the Copilot SDK replaced at its client."""

    @pytest.fixture
    def copilot_sdk(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
        copilot = pytest.importorskip("copilot")
        sdk = SimpleNamespace(sessions=[], sent=[])

        class Session:
            session_id = "copilot-1"

            def __init__(self, config: dict[str, Any]) -> None:
                self.config = config
                self.handler: Any = None

            def on(self, handler: Any) -> None:
                self.handler = handler

            async def send(self, prompt: str) -> None:
                sdk.sent.append(prompt)
                (run_folder,) = (tmp_path / "scripts").iterdir()  # the run's own folder, where the agent writes its client
                (run_folder / "api_client.py").write_text("print('jobs')\n")
                hooks = self.config["hooks"]
                await hooks["on_pre_tool_use"]({"toolName": "browser_navigate", "toolArgs": {"url": "https://hn.algolia.com"}}, {})
                await hooks["on_post_tool_use"]({"toolName": "browser_navigate", "toolResult": {"textResultForLlm": "navigated"}}, {})
                self.handler(SimpleNamespace(type="session.idle", data=None))

        class Client:
            def __init__(self, **_: Any) -> None:
                pass

            async def start(self) -> None:
                pass

            async def stop(self) -> None:
                pass

            async def create_session(self, **config: Any) -> Any:
                sdk.sessions.append(("new", config))
                return Session(config)

            async def resume_session(self, session_id: str, **config: Any) -> Any:
                sdk.sessions.append((session_id, config))
                return Session(config)

        monkeypatch.setattr(copilot, "CopilotClient", Client)
        return sdk

    def test_a_run_streams_its_tools_keeps_its_session_and_resumes_with_a_new_capture(self, tmp_path, monkeypatch, copilot_sdk):
        from click.testing import CliRunner

        from reverse_api.cli import commands as cli
        from reverse_api.config import ConfigManager
        from reverse_api.runs.session import SessionManager

        config = ConfigManager(tmp_path / "config.json")
        config.config.update({"sdk": "copilot", "agent_provider": "auto", "real_time_sync": False})
        history = SessionManager(tmp_path / "history.json")
        monkeypatch.setattr(context, "config_manager", config)
        monkeypatch.setattr(context, "session_manager", history)

        result = CliRunner().invoke(cli.main, ["agent", "-p", "jobs", "--headless", "-o", str(tmp_path), "--json-stream"])

        events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
        run_id = events[0]["run_id"]
        assert events[0]["event"] == "run_started" and events[0]["sdk"] == "copilot", result.output
        tools = [(e["event"], e["name"]) for e in events if e["event"] in ("tool_start", "tool_end")]
        assert tools == [("tool_start", "browser_navigate"), ("tool_end", "browser_navigate")]
        assert result.exit_code == 0 and events[-1]["event"] == "result" and events[-1]["status"] == "ok", result.output
        ((session, first),) = copilot_sdk.sessions
        assert session == "new"
        args = first["mcp_servers"]["playwright"]["args"]
        assert args[args.index("--run-id") + 1] == run_id
        assert history.get_run(run_id)["sdk_session"]["id"] == "copilot-1"

        monkeypatch.setattr("reverse_api.engines.base.BaseEngineer._prompt_follow_up", AsyncMock(return_value="add auth"))
        cli_runs.resume_run(run_id)

        session, again = copilot_sdk.sessions[1]
        assert session == "copilot-1"
        args = again["mcp_servers"]["playwright"]["args"]
        assert args[args.index("--run-id") + 1].startswith(f"{run_id}-")
        assert copilot_sdk.sent[-1].startswith("add auth\n\n(Temporary files")
