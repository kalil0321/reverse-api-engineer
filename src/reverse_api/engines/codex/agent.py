"""Agent mode on the Codex SDK (see engines/agent.py)."""

from __future__ import annotations

from typing import Any

from ..agent import AgentMode
from .engineer import MCP_STARTUP_TIMEOUT_SEC, CodexEngineer


class CodexAutoEngineer(AgentMode, CodexEngineer):
    """Agent mode on the Codex SDK."""

    def _browser_servers(self) -> dict[str, Any]:
        server = self._browser_server()
        if server is None:
            return {}
        command = server.command()
        return {server.name: {"command": command[0], "args": command[1:], "startup_timeout_sec": MCP_STARTUP_TIMEOUT_SEC}}
