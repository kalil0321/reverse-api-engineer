"""Agent mode on the Claude SDK (see engines/agent.py)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from claude_agent_sdk import ClaudeSDKClient

from ...browser.agentbrowser import allowed_tools_agent_browser_agent_mode
from ...browser.chrome import CHROME_DEVTOOLS_MCP_PACKAGE
from ...checks.report import BROWSER_SERVERS
from ...config import PLAYWRIGHT_MCP_PACKAGE
from ..agent import AgentMode
from .engineer import ClaudeEngineer

logger = logging.getLogger(__name__)

# Suppress claude_agent_sdk logs
logging.getLogger("claude_agent_sdk").setLevel(logging.WARNING)
logging.getLogger("claude_agent_sdk._internal.transport.subprocess_cli").setLevel(logging.WARNING)


class ClaudeAutoEngineer(AgentMode, ClaudeEngineer):
    """Agent mode on the Claude SDK."""

    permission_mode = "bypassPermissions"

    def _start_url(self) -> str | None:
        return self.start_url

    def _capture_dirs(self) -> list[Path]:
        return [self.har_path.parent, self.har_path.parent.parent / self.mcp_run_id]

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
