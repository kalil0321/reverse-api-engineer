"""Agent mode on the Claude, OpenCode and Copilot SDKs (see agent_mode.py)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from claude_agent_sdk import ClaudeSDKClient

from .agent_browser import allowed_tools_agent_browser_agent_mode
from .agent_mode import AgentMode
from .chrome_mcp import CHROME_DEVTOOLS_MCP_PACKAGE
from .config import PLAYWRIGHT_MCP_PACKAGE
from .copilot_engineer import CopilotEngineer
from .engineer import ClaudeEngineer
from .opencode_engineer import OpenCodeEngineer
from .opencode_runtime import is_local_url
from .run_report import BROWSER_SERVERS

logger = logging.getLogger(__name__)

# Suppress claude_agent_sdk logs
logging.getLogger("claude_agent_sdk").setLevel(logging.WARNING)
logging.getLogger("claude_agent_sdk._internal.transport.subprocess_cli").setLevel(logging.WARNING)


class ClaudeAutoEngineer(AgentMode, ClaudeEngineer):
    """Agent mode on the Claude SDK."""

    permission_mode = "bypassPermissions"

    def _browser_servers(self) -> dict[str, Any]:
        server = self._browser_server()
        return {server.name: server.stdio()} if server else {}

    def _allowed_tools(self) -> list[str]:
        # With agent-browser the tools are listed, the verification tool by the name the SDK gives an in-process MCP tool.
        if self.agent_provider != "agent-browser":
            return []
        return [*allowed_tools_agent_browser_agent_mode(), "mcp__verification__report_client_verified"]

    async def _first_turn_ended(self, client: ClaudeSDKClient) -> None:
        """A browser server that never connected gives the agent no tool, so no call tells that it failed."""
        if self.agent_provider == "agent-browser" or self._browser_log.worked:
            return
        try:
            status = await asyncio.wait_for(client.get_mcp_status(), timeout=5)
            for server in status["mcpServers"]:
                if server["name"] in BROWSER_SERVERS and server["status"] == "failed":
                    self._browser_log.never_started(str(server.get("error") or "its server did not connect"))
        except Exception:
            logger.debug("no MCP status from Claude", exc_info=True)

    def _failure_hint(self, message: str) -> None:
        if "buffer size" in message.lower() or "1048576" in message or "exceeded maximum buffer" in message.lower():
            self.ui.console.print("\n[yellow]Screenshot too large (exceeds 1MB limit)[/yellow]")
            self.ui.console.print("[dim]Tip: The AI should take element-specific screenshots instead of full-page screenshots.[/dim]")
            self.ui.console.print(
                "[dim]Consider using browser_snapshot() for accessibility tree information when screenshots aren't needed.[/dim]"
            )
        elif "MCP server" in message or "npx" in message:
            if self.agent_provider == "chrome-mcp":
                self.ui.console.print(f"\n[dim]Make sure chrome-devtools-mcp is available: npx {CHROME_DEVTOOLS_MCP_PACKAGE}[/dim]")
                self.ui.console.print("[dim]Chrome 146+ required with auto-connect enabled at chrome://inspect/#remote-debugging[/dim]")
            elif self.agent_provider == "agent-browser":
                self.ui.console.print(
                    "\n[dim]agent-browser: ensure `agent-browser` is global (`npm install -g`) or pinned "
                    "via agent_browser_npx_package / RAE_AGENT_BROWSER_PACKAGE, and rerun `reverse-api-engineer`.[/dim]"
                )
            else:
                self.ui.console.print(f"\n[dim]Make sure the Playwright MCP is available: npx {PLAYWRIGHT_MCP_PACKAGE}[/dim]")


class OpenCodeAutoEngineer(AgentMode, OpenCodeEngineer):
    """Agent mode on OpenCode, whose server takes the browser MCP server for the session only."""

    def _get_opencode_mcp_config(self) -> dict | None:
        """The registration of this session's browser server, or None with agent-browser."""
        server = self._browser_server()
        self.mcp_name = f"{server.name}-{self.mcp_run_id}" if server else None
        if server is None:
            return None
        # Direct tools, as the prompts name them: OpenCode would otherwise have the agent call them from code.
        # The first start may download the server. A remote OpenCode starts it on its own machine, through npx.
        command = server.command(here=is_local_url(self.BASE_URL))
        return {"type": "local", "command": command, "codemode": False, "timeout": {"startup": 120_000}}

    def _failure_hint(self, message: str) -> None:
        if "buffer size" in message.lower() or "1048576" in message or "exceeded maximum buffer" in message.lower():
            self.opencode_ui.console.print("\n[yellow]⚠ Screenshot too large (exceeds 1MB limit)[/yellow]")
            self.opencode_ui.console.print("[dim]Tip: The AI should take element-specific screenshots instead of full-page screenshots.[/dim]")
            self.opencode_ui.console.print(
                "[dim]Consider using browser_snapshot() for accessibility tree information when screenshots aren't needed.[/dim]"
            )


class CopilotAutoEngineer(AgentMode, CopilotEngineer):
    """Agent mode on the Copilot SDK."""

    def _browser_servers(self) -> dict[str, Any]:
        server = self._browser_server()
        if server is None:
            return {}
        command = server.command()
        return {server.name: {"type": "local", "command": command[0], "args": command[1:], "tools": ["*"], "timeout": 30000}}

    def _failure_hint(self, message: str) -> None:
        if "buffer size" in message.lower() or "1048576" in message or "exceeded maximum buffer" in message.lower():
            self.ui.console.print("\n[yellow]Screenshot too large (exceeds 1MB limit)[/yellow]")
            self.ui.console.print("[dim]Tip: The AI should take element-specific screenshots instead of full-page screenshots.[/dim]")
        else:
            super()._failure_hint(message)
