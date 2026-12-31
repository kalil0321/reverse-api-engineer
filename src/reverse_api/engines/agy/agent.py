"""Agent mode on the agy CLI (see engines/agent.py)."""

from __future__ import annotations

import asyncio
from typing import Any

from rich.markup import escape

from ..agent import AgentMode
from .engineer import AgyEngineer
from .servers import BrowserServerEntry, reclaim_left_servers


class AgyAutoEngineer(AgentMode, AgyEngineer):
    """Agent mode on agy: rae's browser MCP server is in agy's configuration for the run, then removed, and one that an
    earlier run could not remove is removed first. With agent-browser the agent runs the browser from the shell."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._entry: BrowserServerEntry | None = None

    async def _before_turns(self) -> bool:
        await asyncio.to_thread(reclaim_left_servers)  # first, whatever this run's browser: an earlier run's may be left
        server = self._browser_server()
        if server is None:
            return True
        entry = BrowserServerEntry(self.mcp_run_id, server.command())
        self._entry = entry  # set first: an interrupt during the add leaves the removal to _after_turns
        error = await asyncio.to_thread(entry.register)
        if error is None:
            return True
        self._entry = None  # register removed what agy saved
        msg = f"could not add rae's browser MCP server to agy: {error}"
        self.ui.error(msg)
        self.message_store.save_error(msg)
        return False

    async def _after_turns(self) -> None:
        entry, self._entry = self._entry, None
        if entry is None:
            return
        # Shielded, so a second interrupt stops the wait but never cancels the removal, even one still queued for a
        # thread: it runs, after any add in progress, and Python joins the thread before exiting.
        removing = asyncio.get_running_loop().run_in_executor(None, entry.unregister)
        removed = await asyncio.shield(removing)
        if not removed:
            self.ui.console.print(f"  [yellow]could not remove {escape(entry.name)} from agy's MCP servers; the next agent run will[/yellow]")

    async def _opening_message(self, brief: str) -> str | None:
        message = await super()._opening_message(brief)
        if message and self._entry is not None:
            # Two runs at once each see both servers: the agent must use its own, a resumed one included.
            message += f"\n\nYour browser is the MCP server `{self._entry.name}`. Use its tools only, not another browser server's."
        return message
