"""Agent mode on the Copilot SDK (see engines/agent.py)."""

from __future__ import annotations

from typing import Any

from ..agent import AgentMode
from .engineer import CopilotEngineer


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
            self.ui.console.print("[dim]Tip: The agent should take element-specific screenshots instead of full-page screenshots.[/dim]")
        else:
            super()._failure_hint(message)
