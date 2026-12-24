"""Agent mode on the Cursor SDK (see engines/agent.py)."""

from __future__ import annotations

from typing import Any

from ..agent import AgentMode
from .engineer import CursorEngineer


class CursorAutoEngineer(AgentMode, CursorEngineer):
    """Agent mode on the Cursor SDK."""

    def _browser_servers(self) -> dict[str, Any]:
        server = self._browser_server()
        return {server.name: server.stdio()} if server else {}
