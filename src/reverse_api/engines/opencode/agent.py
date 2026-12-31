"""Agent mode on OpenCode (see engines/agent.py)."""

from __future__ import annotations

from ..agent import AgentMode
from .engineer import OpenCodeEngineer
from .urls import is_local_url


class OpenCodeAutoEngineer(AgentMode, OpenCodeEngineer):
    """Agent mode on OpenCode, whose server takes the browser MCP server for the session only."""

    def _credentials_shown_by(self) -> str | None:
        local = self.sandboxed or is_local_url(self.BASE_URL)  # a sandboxed run starts its own server here
        return super()._credentials_shown_by() or (None if local else "a browser started by a remote OpenCode server")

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
            self.opencode_ui.console.print("[dim]Tip: The agent should take element-specific screenshots instead of full-page screenshots.[/dim]")
            self.opencode_ui.console.print(
                "[dim]Consider using browser_snapshot() for accessibility tree information when screenshots aren't needed.[/dim]"
            )
