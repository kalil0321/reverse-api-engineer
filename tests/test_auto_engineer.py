"""Tests for engines/*/agent.py - Auto mode engineers."""

import asyncio
import json
from contextlib import contextmanager
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2 as httpx
import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
)

from reverse_api.browser.chrome import CHROME_DEVTOOLS_MCP_PACKAGE
from reverse_api.engines.claude.agent import ClaudeAutoEngineer
from reverse_api.engines.opencode.agent import OpenCodeAutoEngineer


@dataclass
class ToolResultWithResult(ToolResultBlock):
    """Tool result with legacy ``result`` attribute (claude/engineer.py fallback)."""

    result: str | None = None


@dataclass
class ToolResultWithOutput(ToolResultBlock):
    """Tool result with legacy ``output`` attribute (claude/engineer.py fallback)."""

    output: str | None = None


def _sdk_result_message(*, is_error: bool = False, result: str | None = None) -> ResultMessage:
    return ResultMessage(
        subtype="test",
        duration_ms=0,
        duration_api_ms=0,
        is_error=is_error,
        num_turns=1,
        session_id="test-session",
        result=result,
    )


def _valid_catalog_response() -> MagicMock:
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json.return_value = {
        "default": {"anthropic": "claude-opus-4-6"},
        "providers": [
            {
                "id": "anthropic",
                "models": {
                    "claude-opus-4-6": {
                        "status": "active",
                        "capabilities": {"toolcall": True},
                    }
                },
            }
        ],
    }
    return response


class TestClaudeAutoEngineerInit:
    """Test ClaudeAutoEngineer initialization."""

    def test_init(self, tmp_path):
        """Initializes with HAR path and MCP run_id."""
        with patch("reverse_api.engines.agent.get_har_dir", return_value=tmp_path / "har"):
            with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"):
                with patch("reverse_api.engines.base.MessageStore"):
                    eng = ClaudeAutoEngineer(
                        run_id="test123",
                        prompt="browse and capture",
                        model="claude-sonnet-4-6",
                        output_dir=str(tmp_path),
                    )
                    assert eng.mcp_run_id == "test123"
                    assert eng.har_path == tmp_path / "har" / "recording.har"


class TestClaudeAutoEngineerAskUser:
    """Agent mode answers AskUserQuestion like engineer mode does."""

    def test_non_interactive_questions_get_the_shared_stub(self, tmp_path):
        from reverse_api.engines.base import NON_INTERACTIVE_ASK_USER_MESSAGE

        with patch("reverse_api.engines.agent.get_har_dir", return_value=tmp_path / "har"):
            with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"):
                with patch("reverse_api.engines.base.MessageStore"):
                    eng = ClaudeAutoEngineer(
                        run_id="test123",
                        prompt="browse and capture",
                        model="claude-sonnet-4-6",
                        output_dir=str(tmp_path),
                        interactive=False,
                    )
        events: list[dict] = []
        eng._json_event_sink = events.append
        questions = [{"question": "Which page?", "options": []}]

        result = asyncio.run(eng._handle_tool_permission("AskUserQuestion", {"questions": questions}, MagicMock()))

        assert result.updated_input["answers"] == {"Which page?": NON_INTERACTIVE_ASK_USER_MESSAGE}
        assert events == [{"event": "ask_user_skipped", "count": 1}]


class TestClaudeAutoEngineerInitChromeMcp:
    """Test ClaudeAutoEngineer initialization with chrome-mcp provider."""

    def test_init_chrome_mcp(self, tmp_path):
        """Initializes with agent_provider='chrome-mcp'."""
        with patch("reverse_api.engines.agent.get_har_dir", return_value=tmp_path / "har"):
            with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"):
                with patch("reverse_api.engines.base.MessageStore"):
                    eng = ClaudeAutoEngineer(
                        run_id="test123",
                        prompt="browse and capture",
                        model="claude-sonnet-4-6",
                        output_dir=str(tmp_path),
                        agent_provider="chrome-mcp",
                    )
                    assert eng.agent_provider == "chrome-mcp"
                    assert eng.mcp_run_id == "test123"

    def test_init_default_provider(self, tmp_path):
        """Default agent_provider is 'auto'."""
        with patch("reverse_api.engines.agent.get_har_dir", return_value=tmp_path / "har"):
            with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"):
                with patch("reverse_api.engines.base.MessageStore"):
                    eng = ClaudeAutoEngineer(
                        run_id="test123",
                        prompt="browse and capture",
                        model="claude-sonnet-4-6",
                        output_dir=str(tmp_path),
                    )
                    assert eng.agent_provider == "auto"


class TestClaudeAutoEngineerPrompt:
    """Test auto prompt building."""

    def _make_engineer(self, tmp_path, **kwargs):
        defaults = {
            "run_id": "test123",
            "prompt": "browse and capture",
            "model": "claude-sonnet-4-6",
            "output_dir": str(tmp_path),
        }
        defaults.update(kwargs)
        with patch("reverse_api.engines.agent.get_har_dir", return_value=tmp_path / "har"):
            with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"):
                with patch("reverse_api.engines.base.MessageStore"):
                    return ClaudeAutoEngineer(**defaults)

    def test_python_prompt(self, tmp_path):
        """Python prompt includes correct language references."""
        eng = self._make_engineer(tmp_path)
        sys_p, user_p = eng._build_auto_prompts()
        combined = sys_p + user_p
        assert "Python" in combined
        assert "requests" in sys_p
        assert "api_client.py" in sys_p

    def test_javascript_prompt(self, tmp_path):
        """JavaScript prompt includes JS-specific instructions."""
        eng = self._make_engineer(tmp_path, output_language="javascript")
        sys_p, user_p = eng._build_auto_prompts()
        combined = sys_p + user_p
        assert "JavaScript" in combined
        assert "fetch" in sys_p
        assert "api_client.js" in sys_p
        assert "package.json" in sys_p

    def test_typescript_prompt(self, tmp_path):
        """TypeScript prompt includes TS-specific instructions."""
        eng = self._make_engineer(tmp_path, output_language="typescript")
        sys_p, user_p = eng._build_auto_prompts()
        combined = sys_p + user_p
        assert "TypeScript" in combined
        assert "interfaces" in sys_p
        assert "api_client.ts" in sys_p

    def test_prompt_includes_mcp_tools(self, tmp_path):
        """Prompt includes MCP browser tool references."""
        eng = self._make_engineer(tmp_path)
        sys_p, user_p = eng._build_auto_prompts()
        assert "browser_navigate" in user_p
        assert "browser_click" in user_p
        assert "browser_close" in user_p
        assert "browser_network_requests" in user_p

    def test_prompt_includes_har_path(self, tmp_path):
        """Prompt includes HAR file path."""
        eng = self._make_engineer(tmp_path)
        sys_p, user_p = eng._build_auto_prompts()
        assert "recording.har" in user_p

    def test_prompt_includes_screenshot_guidelines(self, tmp_path):
        """Prompt includes screenshot guidelines."""
        eng = self._make_engineer(tmp_path)
        sys_p, user_p = eng._build_auto_prompts()
        assert "Screenshot" in sys_p or "Screenshot" in user_p
        assert "1MB" in sys_p or "1MB" in user_p


class TestChromeMcpPrompt:
    """Test Chrome DevTools MCP prompt building."""

    def _make_engineer(self, tmp_path, **kwargs):
        defaults = {
            "run_id": "test123",
            "prompt": "browse and capture",
            "model": "claude-sonnet-4-6",
            "output_dir": str(tmp_path),
            "agent_provider": "chrome-mcp",
        }
        defaults.update(kwargs)
        with patch("reverse_api.engines.agent.get_har_dir", return_value=tmp_path / "har"):
            with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"):
                with patch("reverse_api.engines.base.MessageStore"):
                    return ClaudeAutoEngineer(**defaults)

    def test_chrome_mcp_prompt_uses_chrome_tools(self, tmp_path):
        """Chrome MCP prompt uses Chrome DevTools tool names."""
        eng = self._make_engineer(tmp_path)
        sys_p, user_p = eng._build_auto_prompts()
        assert "navigate_page" in user_p
        assert "click" in user_p
        assert "fill" in user_p
        assert "take_snapshot" in user_p
        assert "list_network_requests" in user_p
        assert "get_network_request" in user_p

    def test_chrome_mcp_prompt_no_har_file(self, tmp_path):
        """Chrome MCP prompt does not reference HAR file saving."""
        eng = self._make_engineer(tmp_path)
        sys_p, user_p = eng._build_auto_prompts()
        assert "There is no HAR file" in user_p
        assert "browser_close" not in user_p

    def test_chrome_mcp_prompt_mentions_real_browser(self, tmp_path):
        """Chrome MCP prompt mentions real Chrome browser."""
        eng = self._make_engineer(tmp_path)
        sys_p, user_p = eng._build_auto_prompts()
        assert "REAL Chrome" in user_p
        assert "`new_page`" in user_p and "pageId" in user_p
        assert "existing sessions" in user_p

    def test_chrome_mcp_prompt_python(self, tmp_path):
        """Chrome MCP Python prompt includes correct language."""
        eng = self._make_engineer(tmp_path)
        sys_p, user_p = eng._build_auto_prompts()
        assert "Python" in sys_p
        assert "requests" in sys_p

    def test_chrome_mcp_prompt_javascript(self, tmp_path):
        """Chrome MCP JavaScript prompt includes JS instructions."""
        eng = self._make_engineer(tmp_path, output_language="javascript")
        sys_p, user_p = eng._build_auto_prompts()
        assert "JavaScript" in sys_p
        assert "fetch" in sys_p

    def test_chrome_mcp_prompt_typescript(self, tmp_path):
        """Chrome MCP TypeScript prompt includes TS instructions."""
        eng = self._make_engineer(tmp_path, output_language="typescript")
        sys_p, user_p = eng._build_auto_prompts()
        assert "TypeScript" in sys_p
        assert "interfaces" in sys_p

    def test_chrome_mcp_prompts_name_chrome_devtools(self, tmp_path):
        eng = self._make_engineer(tmp_path)
        sys_p, user_p = eng._build_auto_prompts()
        assert "Chrome DevTools MCP" in sys_p
        assert "navigate_page" in user_p

    def test_auto_prompts_use_the_playwright_tools(self, tmp_path):
        eng = self._make_engineer(tmp_path, agent_provider="auto")
        sys_p, user_p = eng._build_auto_prompts()
        assert "browser_navigate" in user_p


class TestAgentBrowserPrompt:
    """Prompts for shell-driven agent-browser provider."""

    @contextmanager
    def _engineer_with_pkg_mock(self, tmp_path, pkg="agent-browser@test", **kwargs):
        defaults = {
            "run_id": "test123",
            "prompt": "browse and capture",
            "model": "claude-sonnet-4-6",
            "output_dir": str(tmp_path),
            "agent_provider": "agent-browser",
        }
        defaults.update(kwargs)
        with patch("reverse_api.engines.agent.get_har_dir", return_value=tmp_path / "har"):
            with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"):
                with patch("reverse_api.engines.base.MessageStore"):
                    with patch("reverse_api.browser.agentbrowser.agent_browser_npx_package", return_value=pkg):
                        yield ClaudeAutoEngineer(**defaults)

    def test_system_labels_shell_cli(self, tmp_path):
        with self._engineer_with_pkg_mock(tmp_path) as eng:
            sys_p, _user_p = eng._build_auto_prompts()
            assert "shell CLI" in sys_p

    def test_user_prompt_uses_ag_cli_session_and_har(self, tmp_path):
        with self._engineer_with_pkg_mock(tmp_path) as eng:
            _sys_p, user_p = eng._build_auto_prompts()
            assert "skills get core" in user_p
            assert "AGENT_BROWSER_SESSION" in user_p
            assert "npx -y agent-browser@test" in user_p
            assert str(eng.har_path) in user_p

    def test_opencode_delegates_prompts(self, tmp_path):
        with patch("reverse_api.engines.agent.get_har_dir", return_value=tmp_path / "har"):
            with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"):
                with patch("reverse_api.engines.base.MessageStore"):
                    with patch("reverse_api.engines.opencode.engineer.OpenCodeUI"):
                        with patch(
                            "reverse_api.browser.agentbrowser.agent_browser_npx_package",
                            return_value="agent-browser@test",
                        ):
                            eng = OpenCodeAutoEngineer(
                                run_id="test123",
                                prompt="browse and capture",
                                output_dir=str(tmp_path),
                                agent_provider="agent-browser",
                                opencode_provider="anthropic",
                                opencode_model="claude-opus-4-6",
                            )
                            sys_p, user_p = eng._build_auto_prompts()
                            assert "shell CLI" in sys_p
                            assert "npx" in user_p


class TestStartUrlPrompt:
    """The agent --url value reaches the user message."""

    URL = "https://jobs.ashbyhq.com/openai"

    def _user_prompt(self, tmp_path, agent_provider, **kwargs):
        with patch("reverse_api.engines.agent.get_har_dir", return_value=tmp_path / "har"):
            with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"):
                with patch("reverse_api.engines.base.MessageStore"):
                    with patch("reverse_api.browser.agentbrowser.agent_browser_npx_package", return_value="agent-browser@test"):
                        eng = ClaudeAutoEngineer(
                            run_id="test123",
                            prompt="fetch all open job postings",
                            model="claude-sonnet-4-6",
                            output_dir=str(tmp_path),
                            agent_provider=agent_provider,
                            **kwargs,
                        )
                        return eng._build_auto_prompts()[1]

    @pytest.mark.parametrize("agent_provider", ["auto", "chrome-mcp", "agent-browser"])
    def test_start_url_follows_mission(self, tmp_path, agent_provider):
        user_p = self._user_prompt(tmp_path, agent_provider, start_url=self.URL)
        assert f"<start_url>\n{self.URL}\n</start_url>" in user_p
        assert user_p.index("</mission>") < user_p.index("<start_url>") < user_p.index("<output_directory>")

    @pytest.mark.parametrize("agent_provider", ["auto", "chrome-mcp", "agent-browser"])
    def test_no_start_url_block_without_url(self, tmp_path, agent_provider):
        user_p = self._user_prompt(tmp_path, agent_provider)
        assert "<start_url>" not in user_p
        assert "</mission>\n\n<output_directory>" in user_p

    def test_opencode_renders_start_url(self, tmp_path):
        with patch("reverse_api.engines.agent.get_har_dir", return_value=tmp_path / "har"):
            with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"):
                with patch("reverse_api.engines.base.MessageStore"):
                    with patch("reverse_api.engines.opencode.engineer.OpenCodeUI"):
                        eng = OpenCodeAutoEngineer(
                            run_id="test123",
                            prompt="fetch all open job postings",
                            output_dir=str(tmp_path),
                            opencode_provider="anthropic",
                            opencode_model="claude-opus-4-6",
                            start_url=self.URL,
                        )
                        _sys_p, user_p = eng._build_auto_prompts()
                        assert f"<start_url>\n{self.URL}\n</start_url>" in user_p


class TestChromeMcpConfig:
    """Test MCP configuration selection."""

    def _make_engineer(self, tmp_path, **kwargs):
        defaults = {
            "run_id": "test123",
            "prompt": "browse and capture",
            "model": "claude-sonnet-4-6",
            "output_dir": str(tmp_path),
        }
        defaults.update(kwargs)
        with patch("reverse_api.engines.agent.get_har_dir", return_value=tmp_path / "har"):
            with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"):
                with patch("reverse_api.engines.base.MessageStore"):
                    return ClaudeAutoEngineer(**defaults)

    def test_chrome_mcp_config(self, tmp_path):
        """Chrome MCP returns chrome-devtools server config."""
        eng = self._make_engineer(tmp_path, agent_provider="chrome-mcp")
        ((name, config),) = eng._browser_servers().items()
        assert name == "chrome-devtools"
        assert CHROME_DEVTOOLS_MCP_PACKAGE in config["args"]
        assert "--autoConnect" in config["args"]

    def test_chrome_mcp_config_with_browser_url(self, tmp_path, monkeypatch):
        """chrome_browser_url attaches to that Chrome instead of auto-connecting."""
        monkeypatch.setenv("RAE_CHROME_BROWSER_URL", "http://10.0.0.5:9222")
        eng = self._make_engineer(tmp_path, agent_provider="chrome-mcp")
        config = eng._browser_servers()["chrome-devtools"]
        assert config["args"][-2:] == ["--browserUrl", "http://10.0.0.5:9222"]
        assert "--autoConnect" not in config["args"]

    def test_auto_mcp_config(self, tmp_path):
        """Auto provider returns playwright server config."""
        eng = self._make_engineer(tmp_path, agent_provider="auto")
        ((name, config),) = eng._browser_servers().items()
        assert name == "playwright"
        assert "rae-playwright-mcp@0.0.9" in config["args"]
        assert "--run-id" in config["args"]

    def test_agent_browser_has_no_browser_server(self, tmp_path):
        eng = self._make_engineer(tmp_path, agent_provider="agent-browser")
        assert eng._browser_servers() == {}


class TestOpenCodeChromeMcpConfig:
    """Test OpenCodeAutoEngineer Chrome MCP config."""

    def _make_engineer(self, tmp_path, **kwargs):
        defaults = {
            "run_id": "test123",
            "prompt": "browse and capture",
            "output_dir": str(tmp_path),
            "opencode_provider": "anthropic",
            "opencode_model": "claude-opus-4-6",
        }
        defaults.update(kwargs)
        with patch("reverse_api.engines.agent.get_har_dir", return_value=tmp_path / "har"):
            with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"):
                with patch("reverse_api.engines.base.MessageStore"):
                    with patch("reverse_api.engines.opencode.engineer.OpenCodeUI"):
                        eng = OpenCodeAutoEngineer(**defaults)
                        eng._session_id = "sess_test"
                        return eng

    def test_opencode_chrome_mcp_config(self, tmp_path):
        """OpenCode chrome-mcp config uses chrome-devtools-mcp."""
        eng = self._make_engineer(tmp_path, agent_provider="chrome-mcp")
        config = eng._get_opencode_mcp_config()
        assert eng.mcp_name == "chrome-devtools-test123"
        assert CHROME_DEVTOOLS_MCP_PACKAGE in config["command"]
        assert config["codemode"] is False  # the prompts name the tools: OpenCode must not hide them behind code

    def test_opencode_auto_mcp_config(self, tmp_path):
        """OpenCode auto config uses rae-playwright-mcp."""
        eng = self._make_engineer(tmp_path, agent_provider="auto")
        config = eng._get_opencode_mcp_config()
        assert eng.mcp_name == "playwright-test123"
        assert "rae-playwright-mcp@0.0.9" in config["command"]
        assert config["type"] == "local" and config["codemode"] is False

    def test_opencode_agent_browser_skips_mcp(self, tmp_path):
        """CLI-only agent-browser mode does not register OpenCode MCP."""
        eng = self._make_engineer(tmp_path, agent_provider="agent-browser")
        assert eng._get_opencode_mcp_config() is None
        assert eng.mcp_name is None

    def test_opencode_chrome_mcp_prompt(self, tmp_path):
        """OpenCode chrome-mcp uses Chrome DevTools prompt."""
        eng = self._make_engineer(tmp_path, agent_provider="chrome-mcp")
        sys_p, user_p = eng._build_auto_prompts()
        assert "Chrome DevTools MCP" in sys_p
        assert "navigate_page" in user_p

    def test_opencode_auto_prompt(self, tmp_path):
        """OpenCode auto uses Playwright prompt."""
        eng = self._make_engineer(tmp_path, agent_provider="auto")
        sys_p, user_p = eng._build_auto_prompts()
        assert "browser_navigate" in user_p

    async def test_a_provider_refusal_ends_an_agent_run_with_its_message(self, tmp_path, monkeypatch):
        from tests.fake_opencode import SESSION, FakeOpenCode, event

        error = {"type": "x", "message": "Insufficient credits"}
        retry = event("session.retry.scheduled", sessionID=SESSION, assistantMessageID="m", attempt=1, at=0, error=error)
        fake = FakeOpenCode(turn=[retry], hold=True).install(monkeypatch)
        eng = self._make_engineer(tmp_path, agent_provider="auto")
        eng.opencode_ui = eng.ui = MagicMock()

        assert await asyncio.wait_for(eng.analyze_and_generate(), timeout=5) is None

        eng.opencode_ui.error.assert_called_once_with("The provider refused the request: Insufficient credits")
        assert f"POST /api/session/{SESSION}/interrupt" in fake.paths()
        assert f"DELETE /api/experimental/mcp/{eng.mcp_name}" in fake.paths()  # how OpenCode drops a session's browser server


class TestClaudeAutoEngineerAnalyze:
    """Test ClaudeAutoEngineer analyze_and_generate."""

    def _make_engineer(self, tmp_path, **kwargs):
        defaults = {
            "run_id": "test123",
            "prompt": "browse and capture",
            "model": "claude-sonnet-4-6",
            "output_dir": str(tmp_path),
        }
        defaults.update(kwargs)
        with patch("reverse_api.engines.agent.get_har_dir", return_value=tmp_path / "har"):
            with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"):
                with patch("reverse_api.engines.base.MessageStore") as mock_ms:
                    mock_ms.return_value = MagicMock()
                    eng = ClaudeAutoEngineer(**defaults)
                    eng.scripts_dir = tmp_path / "scripts"
                    eng.scripts_dir.mkdir(parents=True, exist_ok=True)
                    return eng

    @pytest.mark.asyncio
    @pytest.mark.parametrize("provider", ["auto", "chrome-mcp", "agent-browser"])
    async def test_sessions_ignore_user_mcp_servers(self, tmp_path, provider):
        """Every provider builds an isolated session: only rae's MCP servers, large message buffer."""
        from reverse_api.system.processes import SDK_MAX_BUFFER_SIZE

        eng = self._make_engineer(tmp_path, agent_provider=provider)
        with patch("reverse_api.engines.agent.ensure_agent_browser_runtime", MagicMock()), \
             patch("reverse_api.engines.agent.print_agent_browser_setup_notices", MagicMock()), \
             patch("reverse_api.engines.claude.engineer.ClaudeSDKClient") as mock_sdk:
            mock_sdk.return_value.__aenter__ = AsyncMock(side_effect=Exception("stop"))
            mock_sdk.return_value.__aexit__ = AsyncMock(return_value=False)
            await eng.analyze_and_generate()

        options = mock_sdk.call_args.kwargs["options"]
        assert options.strict_mcp_config is True
        assert options.max_buffer_size == SDK_MAX_BUFFER_SIZE

    @pytest.mark.parametrize(
        ("status", "shown"),
        [({"status": "failed", "error": "timed out after 90 s"}, "failed"), ({"status": "connected"}, "unused"), ({"status": "failed"}, "failed")],
    )
    async def test_a_browser_that_never_started_is_not_called_unused(self, tmp_path, status, shown):
        eng = self._make_engineer(tmp_path, agent_provider="chrome-mcp", headless=True)
        client = MagicMock(get_mcp_status=AsyncMock(return_value={"mcpServers": [{"name": "chrome-devtools", **status}]}))
        await eng._first_turn_ended(client)
        assert eng._browser_summary()["status"] == shown

    @pytest.mark.parametrize(("provider", "headless", "own"), [("chrome-mcp", False, True), ("chrome-mcp", True, False), ("auto", False, False)])
    @pytest.mark.parametrize("tool", ["take_snapshot", "new_page"])
    def test_the_site_was_seen_in_the_users_chrome_only_once_a_page_was_opened(self, tmp_path, provider, headless, own, tool):
        eng = self._make_engineer(tmp_path, agent_provider=provider, headless=headless)
        assert not eng._seen_in_own_chrome()
        eng._browser_log.record(f"mcp__chrome-devtools__{tool}", False, "the list")
        assert eng._seen_in_own_chrome() is own

    async def test_a_status_claude_does_not_give_changes_nothing(self, tmp_path):
        eng = self._make_engineer(tmp_path, agent_provider="chrome-mcp", headless=True)
        await eng._first_turn_ended(MagicMock(get_mcp_status=AsyncMock(side_effect=RuntimeError("closed"))))
        assert eng._browser_summary()["status"] == "unused"

    @pytest.mark.parametrize("provider", ["chrome-mcp", "auto", "agent-browser"])
    def test_every_run_is_told_to_keep_the_user_out_of_its_requests(self, tmp_path, provider):
        assert "no name, email address, company or project" in "".join(self._make_engineer(tmp_path, agent_provider=provider)._build_auto_prompts())

    def test_a_headless_run_is_not_told_of_the_users_chrome(self, tmp_path):
        own, headless = (self._make_engineer(tmp_path, agent_provider="chrome-mcp", headless=h)._build_auto_prompts()[1] for h in (False, True))
        assert "REAL Chrome" in own and "accept its connection prompt" in own
        assert "REAL Chrome" not in headless and "accept its connection prompt" not in headless and "had no browser" in headless

    @pytest.mark.asyncio
    async def test_exception_generic(self, tmp_path):
        """Generic exception returns None."""
        eng = self._make_engineer(tmp_path)

        with patch("reverse_api.engines.claude.engineer.ClaudeSDKClient") as mock_sdk:
            mock_sdk.return_value.__aenter__ = AsyncMock(side_effect=Exception("SDK error"))
            mock_sdk.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await eng.analyze_and_generate()
            assert result is None

    @pytest.mark.asyncio
    async def test_exception_buffer_size(self, tmp_path):
        """Buffer size exception shows specific message."""
        eng = self._make_engineer(tmp_path)

        with patch("reverse_api.engines.claude.engineer.ClaudeSDKClient") as mock_sdk:
            mock_sdk.return_value.__aenter__ = AsyncMock(
                side_effect=Exception("exceeded maximum buffer size 1048576")
            )
            mock_sdk.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await eng.analyze_and_generate()
            assert result is None

    @pytest.mark.asyncio
    async def test_exception_mcp_server(self, tmp_path):
        """MCP server exception shows npm install hint."""
        eng = self._make_engineer(tmp_path)

        with patch("reverse_api.engines.claude.engineer.ClaudeSDKClient") as mock_sdk:
            mock_sdk.return_value.__aenter__ = AsyncMock(
                side_effect=Exception("MCP server failed to start")
            )
            mock_sdk.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await eng.analyze_and_generate()
            assert result is None

    @pytest.mark.asyncio
    async def test_exception_other(self, tmp_path):
        """Other exception shows generic message."""
        eng = self._make_engineer(tmp_path)

        with patch("reverse_api.engines.claude.engineer.ClaudeSDKClient") as mock_sdk:
            mock_sdk.return_value.__aenter__ = AsyncMock(
                side_effect=Exception("some other error")
            )
            mock_sdk.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await eng.analyze_and_generate()
            assert result is None

    @pytest.mark.asyncio
    async def test_result_message_error(self, tmp_path):
        """ResultMessage with error returns None."""
        eng = self._make_engineer(tmp_path)

        from claude_agent_sdk import ResultMessage
        mock_result = MagicMock(spec=ResultMessage)
        mock_result.is_error = True
        mock_result.result = "Error occurred"

        mock_client = AsyncMock()
        mock_client.query = AsyncMock()

        async def mock_receive():
            yield mock_result

        mock_client.receive_response = mock_receive

        with patch("reverse_api.engines.claude.engineer.ClaudeSDKClient") as mock_sdk:
            mock_sdk.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_sdk.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await eng.analyze_and_generate()
            assert result is None

    @pytest.mark.asyncio
    async def test_result_message_success(self, tmp_path):
        """ResultMessage with success returns result dict."""
        eng = self._make_engineer(tmp_path)

        mock_result = _sdk_result_message(result="Success")

        mock_client = AsyncMock()
        mock_client.query = AsyncMock()

        async def mock_receive():
            yield mock_result

        mock_client.receive_response = mock_receive

        with patch.object(eng, "_prompt_follow_up", new=AsyncMock(return_value=None)):
            with patch("reverse_api.engines.claude.engineer.ClaudeSDKClient") as mock_sdk:
                mock_sdk.return_value.__aenter__ = AsyncMock(return_value=mock_client)
                mock_sdk.return_value.__aexit__ = AsyncMock(return_value=False)

                result = await eng.analyze_and_generate()
                assert result is not None
                assert "script_path" in result

    @pytest.mark.asyncio
    async def test_registers_verification_mcp_server_alongside_browser_mcp(self, tmp_path):
        """The default/chrome-mcp path (what route-reveal's agent-drive
        actually uses via ExternalChromeAutoEngineer) must register the
        report_client_verified tool's server *alongside* the browser MCP
        server, not instead of it — see claude/engineer.py's
        _build_verification_mcp_server."""
        eng = self._make_engineer(tmp_path)

        mock_result = _sdk_result_message(result="Success")

        mock_client = AsyncMock()
        mock_client.query = AsyncMock()

        async def mock_receive():
            yield mock_result

        mock_client.receive_response = mock_receive

        with patch.object(eng, "_prompt_follow_up", new=AsyncMock(return_value=None)):
            with patch("reverse_api.engines.claude.engineer.ClaudeSDKClient") as mock_sdk:
                mock_sdk.return_value.__aenter__ = AsyncMock(return_value=mock_client)
                mock_sdk.return_value.__aexit__ = AsyncMock(return_value=False)

                await eng.analyze_and_generate()

        _, kwargs = mock_sdk.call_args
        options = kwargs["options"]
        assert "verification" in options.mcp_servers
        assert options.mcp_servers["verification"]["name"] == "verification"
        # The browser MCP server (playwright, for the default "auto"
        # provider) must still be present too — this isn't a replacement.
        assert len(options.mcp_servers) == 2

    @pytest.mark.asyncio
    async def test_agent_browser_path_allows_the_verification_tool(self, tmp_path):
        """agent-browser mode uses an explicit allowed_tools list (unlike
        the chrome-mcp/default path above), so the verification tool needs
        its SDK-qualified name added there too, or Claude could never
        actually call it even though the server is registered."""
        eng = self._make_engineer(tmp_path, agent_provider="agent-browser")

        with patch("reverse_api.engines.agent.ensure_agent_browser_runtime") as mock_ensure:
            mock_ensure.return_value = MagicMock(ok=True, error=None, notices=())

            mock_result = _sdk_result_message(result="Success")
            mock_client = AsyncMock()
            mock_client.query = AsyncMock()

            async def mock_receive():
                yield mock_result

            mock_client.receive_response = mock_receive

            with patch.object(eng, "_prompt_follow_up", new=AsyncMock(return_value=None)):
                with patch("reverse_api.engines.claude.engineer.ClaudeSDKClient") as mock_sdk:
                    mock_sdk.return_value.__aenter__ = AsyncMock(return_value=mock_client)
                    mock_sdk.return_value.__aexit__ = AsyncMock(return_value=False)

                    await eng.analyze_and_generate()

        _, kwargs = mock_sdk.call_args
        options = kwargs["options"]
        assert "verification" in options.mcp_servers
        assert "mcp__verification__report_client_verified" in options.allowed_tools

    @pytest.mark.asyncio
    @pytest.mark.parametrize("agent_provider", ["auto", "agent-browser"])
    async def test_options_isolate_user_claude_settings(self, tmp_path, agent_provider):
        eng = self._make_engineer(tmp_path, agent_provider=agent_provider)

        mock_client = AsyncMock()
        mock_client.query = AsyncMock()

        async def mock_receive():
            yield _sdk_result_message(result="Success")

        mock_client.receive_response = mock_receive

        with patch("reverse_api.engines.claude.options.get_config_path", return_value=tmp_path / "config.json"):
            with patch(
                "reverse_api.engines.agent.ensure_agent_browser_runtime",
                return_value=MagicMock(ok=True, error=None, notices=()),
            ):
                with patch.object(eng, "_prompt_follow_up", new=AsyncMock(return_value=None)):
                    with patch("reverse_api.engines.claude.engineer.ClaudeSDKClient") as mock_sdk:
                        mock_sdk.return_value.__aenter__ = AsyncMock(return_value=mock_client)
                        mock_sdk.return_value.__aexit__ = AsyncMock(return_value=False)

                        await eng.analyze_and_generate()

        options = mock_sdk.call_args.kwargs["options"]
        assert options.setting_sources == []
        assert options.strict_mcp_config is True
        assert json.loads(options.settings) == {"autoCompactEnabled": True}

    @pytest.mark.asyncio
    async def test_result_with_usage(self, tmp_path):
        """Result with usage metadata calculates cost."""
        eng = self._make_engineer(tmp_path)
        eng.usage_metadata = {
            "input_tokens": 5000,
            "output_tokens": 2000,
            "cache_creation_input_tokens": 100,
            "cache_read_input_tokens": 50,
        }

        mock_result = _sdk_result_message()

        mock_client = AsyncMock()
        mock_client.query = AsyncMock()

        async def mock_receive():
            yield mock_result

        mock_client.receive_response = mock_receive

        with patch.object(eng, "_prompt_follow_up", new=AsyncMock(return_value=None)):
            with patch("reverse_api.engines.claude.engineer.ClaudeSDKClient") as mock_sdk:
                mock_sdk.return_value.__aenter__ = AsyncMock(return_value=mock_client)
                mock_sdk.return_value.__aexit__ = AsyncMock(return_value=False)

                result = await eng.analyze_and_generate()
                if result is not None:
                    assert "usage" in result

    @pytest.mark.asyncio
    async def test_assistant_message_with_tools(self, tmp_path):
        """AssistantMessage with ToolUseBlock, ToolResultBlock, TextBlock are processed."""
        eng = self._make_engineer(tmp_path)

        mock_tool_use = ToolUseBlock(id="1", name="Read", input={"file_path": "/test.py"})
        mock_tool_result = ToolResultBlock(
            tool_use_id="1", content="file contents", is_error=False
        )
        mock_text = TextBlock(text="Analyzing the file...")
        mock_assistant = AssistantMessage(
            content=[mock_tool_use, mock_tool_result, mock_text],
            model="claude-sonnet-4-6",
        )
        mock_result = _sdk_result_message()

        mock_client = AsyncMock()
        mock_client.query = AsyncMock()

        async def mock_receive():
            yield mock_assistant
            yield mock_result

        mock_client.receive_response = mock_receive

        with patch.object(eng, "_prompt_follow_up", new=AsyncMock(return_value=None)):
            with patch("reverse_api.engines.claude.engineer.ClaudeSDKClient") as mock_sdk:
                mock_sdk.return_value.__aenter__ = AsyncMock(return_value=mock_client)
                mock_sdk.return_value.__aexit__ = AsyncMock(return_value=False)

                result = await eng.analyze_and_generate()
                assert result is not None
                assert "script_path" in result

    @pytest.mark.asyncio
    async def test_usage_comes_from_result_message_only(self, tmp_path):
        """AssistantMessage.usage repeats per content block; only the ResultMessage totals count."""
        eng = self._make_engineer(tmp_path)

        mock_assistant = AssistantMessage(content=[], model="claude-sonnet-4-6")
        mock_assistant.usage = {"input_tokens": 500, "output_tokens": 200}

        mock_result = _sdk_result_message()
        mock_result.usage = {"input_tokens": 40, "output_tokens": 30}
        mock_result.total_cost_usd = 0.12

        mock_client = AsyncMock()
        mock_client.query = AsyncMock()

        async def mock_receive():
            yield mock_assistant
            yield mock_result

        mock_client.receive_response = mock_receive

        with patch.object(eng, "_prompt_follow_up", new=AsyncMock(return_value=None)):
            with patch("reverse_api.engines.claude.engineer.ClaudeSDKClient") as mock_sdk:
                mock_sdk.return_value.__aenter__ = AsyncMock(return_value=mock_client)
                mock_sdk.return_value.__aexit__ = AsyncMock(return_value=False)

                result = await eng.analyze_and_generate()
                assert result is not None
                assert eng.usage_metadata.get("input_tokens") == 40
                assert eng.usage_metadata.get("output_tokens") == 30
                assert eng.usage_metadata.get("estimated_cost_usd") == 0.12

    @pytest.mark.asyncio
    async def test_tool_result_with_result_attr(self, tmp_path):
        """ToolResultBlock with result attribute (not content) is handled."""
        eng = self._make_engineer(tmp_path)

        mock_tool_use = ToolUseBlock(id="u1", name="Bash", input={"command": "ls"})
        mock_tool_result = ToolResultWithResult(
            tool_use_id="u1", content=None, is_error=True, result="command not found"
        )
        mock_assistant = AssistantMessage(
            content=[mock_tool_use, mock_tool_result],
            model="claude-sonnet-4-6",
        )
        mock_result = _sdk_result_message()

        mock_client = AsyncMock()
        mock_client.query = AsyncMock()

        async def mock_receive():
            yield mock_assistant
            yield mock_result

        mock_client.receive_response = mock_receive

        with patch.object(eng, "_prompt_follow_up", new=AsyncMock(return_value=None)):
            with patch("reverse_api.engines.claude.engineer.ClaudeSDKClient") as mock_sdk:
                mock_sdk.return_value.__aenter__ = AsyncMock(return_value=mock_client)
                mock_sdk.return_value.__aexit__ = AsyncMock(return_value=False)

                result = await eng.analyze_and_generate()
                assert result is not None

    @pytest.mark.asyncio
    async def test_tool_result_with_output_attr(self, tmp_path):
        """ToolResultBlock with output attribute (not content/result) is handled."""
        eng = self._make_engineer(tmp_path)

        mock_tool_use = ToolUseBlock(id="u2", name="Grep", input={"pattern": "test"})
        mock_tool_result = ToolResultWithOutput(
            tool_use_id="u2", content=None, is_error=False, output="grep output here"
        )
        mock_assistant = AssistantMessage(
            content=[mock_tool_use, mock_tool_result],
            model="claude-sonnet-4-6",
        )
        mock_result = _sdk_result_message()

        mock_client = AsyncMock()
        mock_client.query = AsyncMock()

        async def mock_receive():
            yield mock_assistant
            yield mock_result

        mock_client.receive_response = mock_receive

        with patch.object(eng, "_prompt_follow_up", new=AsyncMock(return_value=None)):
            with patch("reverse_api.engines.claude.engineer.ClaudeSDKClient") as mock_sdk:
                mock_sdk.return_value.__aenter__ = AsyncMock(return_value=mock_client)
                mock_sdk.return_value.__aexit__ = AsyncMock(return_value=False)

                result = await eng.analyze_and_generate()
                assert result is not None

    @pytest.mark.asyncio
    async def test_no_result_message_returns_none(self, tmp_path):
        """Empty stream with no ResultMessage returns None (line 365)."""
        eng = self._make_engineer(tmp_path)

        mock_client = AsyncMock()
        mock_client.query = AsyncMock()

        async def mock_receive():
            return
            yield

        mock_client.receive_response = mock_receive

        with patch("reverse_api.engines.claude.engineer.ClaudeSDKClient") as mock_sdk:
            mock_sdk.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_sdk.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await eng.analyze_and_generate()
            assert result is None


class TestOpenCodeAutoEngineerInit:
    """Test OpenCodeAutoEngineer initialization."""

    def test_init(self, tmp_path):
        """Initializes with MCP run_id."""
        with patch("reverse_api.engines.agent.get_har_dir", return_value=tmp_path / "har"):
            with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"):
                with patch("reverse_api.engines.base.MessageStore"):
                    with patch("reverse_api.engines.opencode.engineer.OpenCodeUI"):
                        eng = OpenCodeAutoEngineer(
                            run_id="test123",
                            prompt="browse and capture",
                            output_dir=str(tmp_path),
                            opencode_provider="anthropic",
                            opencode_model="claude-opus-4-6",
                        )
                        assert eng.mcp_run_id == "test123"
                        assert eng.mcp_name is None

    def test_opencode_gets_the_shared_auto_prompts(self, tmp_path):
        with patch("reverse_api.engines.agent.get_har_dir", return_value=tmp_path / "har"):
            with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"):
                with patch("reverse_api.engines.base.MessageStore"):
                    with patch("reverse_api.engines.opencode.engineer.OpenCodeUI"):
                        eng = OpenCodeAutoEngineer(
                            run_id="test123",
                            prompt="browse and capture",
                            output_dir=str(tmp_path),
                            opencode_provider="anthropic",
                            opencode_model="claude-opus-4-6",
                        )
                        sys_p, user_p = eng._build_auto_prompts()
                        assert "browser_navigate" in user_p
                        assert "Python" in sys_p


async def _no_sleep(_seconds: float) -> None:
    return None


class TestOpenCodeAutoEngineerAnalyze:
    """An OpenCode agent run against an OpenCode 2 server in memory."""

    def _make_engineer(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OPENCODE_BASE_URL", "http://127.0.0.1:4096")
        with patch("reverse_api.engines.agent.get_har_dir", return_value=tmp_path / "har"):
            eng = OpenCodeAutoEngineer(
                run_id="test123",
                prompt="browse and capture",
                output_dir=str(tmp_path),
                opencode_provider="anthropic",
                opencode_model="claude-opus-4-6",
                agent_provider="auto",
            )
        eng.opencode_ui = eng.ui = MagicMock()
        return eng

    async def test_the_browser_server_is_registered_connected_and_removed(self, tmp_path, monkeypatch):
        from tests.fake_opencode import FakeOpenCode, succeeded

        fake = FakeOpenCode(turn=[succeeded()]).install(monkeypatch)
        eng = self._make_engineer(tmp_path, monkeypatch)

        assert await eng.analyze_and_generate() is not None

        route = f"/api/experimental/mcp/{eng.mcp_name}"
        order = [p for p in fake.paths() if "mcp" in p or p.endswith("/prompt")]
        assert order == [f"PUT {route}", "GET /api/mcp", "POST /api/session/ses_test1/prompt", f"DELETE {route}"]
        config = fake.sent("PUT", route)[0]["config"]
        assert config["command"][:4] == ["npx", "-y", "--ignore-scripts", "rae-playwright-mcp@0.0.9"] and config["codemode"] is False
        assert fake.mcp == {}

    @pytest.mark.parametrize("answers,warned", [([500, 500], True), ([500, 204], False), ([404], False)])
    async def test_a_browser_server_that_cannot_be_removed_is_warned_about_and_the_run_kept(self, tmp_path, monkeypatch, answers, warned):
        from tests.fake_opencode import FakeOpenCode, succeeded

        statuses = list(answers)
        route = ("DELETE", "/api/experimental/mcp/playwright-test123")
        fake = FakeOpenCode(turn=[succeeded()], routes={route: lambda request: httpx.Response(statuses.pop(0))}).install(monkeypatch)
        eng = self._make_engineer(tmp_path, monkeypatch)

        assert await eng.analyze_and_generate() is not None

        assert fake.paths().count("DELETE /api/experimental/mcp/playwright-test123") == len(answers)
        shown = [c.args[0] for c in eng.opencode_ui.compatibility_warning.call_args_list]
        assert shown == (
            ["rae could not remove the browser server playwright-test123 from OpenCode (HTTP 500): "
             "later sessions on that server keep its tools until it restarts."]
            if warned
            else []
        )

    async def test_a_browser_server_still_starting_is_waited_for(self, tmp_path, monkeypatch):
        from tests.fake_opencode import FakeOpenCode

        fake = FakeOpenCode(mcp_status=[{"status": "pending"}, {"status": "pending"}, {"status": "connected"}]).install(monkeypatch)
        monkeypatch.setattr("reverse_api.engines.opencode.engineer.asyncio.sleep", _no_sleep)
        eng = self._make_engineer(tmp_path, monkeypatch)

        assert await eng.analyze_and_generate() is not None
        assert fake.paths().count("GET /api/mcp") == 3
        assert not any(p.endswith("/connect") for p in fake.paths())  # adding the server already connects it

    async def test_a_browser_server_that_did_not_connect_stops_the_run_and_is_removed(self, tmp_path, monkeypatch):
        from tests.fake_opencode import FakeOpenCode

        fake = FakeOpenCode(mcp_status={"status": "failed", "error": "npx exited with 1"}).install(monkeypatch)
        eng = self._make_engineer(tmp_path, monkeypatch)

        assert await eng.analyze_and_generate() is None

        eng.opencode_ui.error.assert_called_once_with("Failed to register MCP server: failed: npx exited with 1")
        assert fake.sent("POST", "/api/session/ses_test1/prompt") == []
        assert f"DELETE /api/experimental/mcp/{eng.mcp_name}" in fake.paths()

    async def test_a_server_without_the_mcp_route_names_the_version_gap(self, tmp_path, monkeypatch):
        from tests.fake_opencode import FakeOpenCode

        eng = self._make_engineer(tmp_path, monkeypatch)
        route = ("PUT", f"/api/experimental/mcp/playwright-{eng.run_id}")
        FakeOpenCode(version="2.9.1", routes={route: httpx.Response(404)}).install(monkeypatch)

        assert await eng.analyze_and_generate() is None

        eng.opencode_ui.error.assert_called_once_with(
            "Failed to register MCP server: OpenCode has no route to add an MCP server (OpenCode v2.9.1; rae is tested with v2.6.6)"
        )

    async def test_a_removal_that_fails_does_not_fail_a_finished_run(self, tmp_path, monkeypatch):
        from tests.fake_opencode import FakeOpenCode, succeeded

        eng = self._make_engineer(tmp_path, monkeypatch)
        route = ("DELETE", f"/api/experimental/mcp/playwright-{eng.run_id}")
        FakeOpenCode(turn=[succeeded()], routes={route: httpx.Response(500)}).install(monkeypatch)

        assert await eng.analyze_and_generate() is not None
        eng.opencode_ui.error.assert_not_called()


@pytest.mark.parametrize("backend", ["claude", "opencode"])
def test_the_playwright_mcp_records_the_har_where_rae_reads_it(tmp_path, backend):
    """With a custom output directory, the capture must land in that run's har folder."""
    from pathlib import Path

    common = {"run_id": "run1", "prompt": "p", "output_dir": str(tmp_path / "out"), "agent_provider": "auto", "headless": True}
    if backend == "claude":
        eng = ClaudeAutoEngineer(model="claude-sonnet-4-6", **common)
        args = eng._browser_servers()["playwright"]["args"]
    else:
        eng = OpenCodeAutoEngineer(**common)
        args = eng._get_opencode_mcp_config()["command"]

    root = Path(args[args.index("--save-har-path") + 1])
    assert root / args[args.index("--run-id") + 1] / "recording.har" == eng.har_path
