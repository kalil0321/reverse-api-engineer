"""Agent mode on the Antigravity SDK (see engines/agent.py)."""

from __future__ import annotations

from typing import Any

from ..agent import AgentMode
from .engineer import AntigravityEngineer


class AntigravityAutoEngineer(AgentMode, AntigravityEngineer):
    """Agent mode on the Google Antigravity SDK, wiring the run's browser MCP server."""

    def _mcp_servers(self, ag: Any) -> list[Any]:
        server = self._browser_server()
        if server is None:
            return []
        command = server.command()
        return [
            ag.types.McpStdioServer(
                name=server.name,
                command=command[0],
                args=command[1:],
                timeout_seconds=60,
            )
        ]
