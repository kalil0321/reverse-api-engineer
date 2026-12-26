"""How a conversation with Claude ends when its run is stopped."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

from claude_agent_sdk import ClaudeSDKClient

INTERRUPT_WAIT = 2.0  # seconds Claude Code gets to answer an interrupt


async def interrupt(client: ClaudeSDKClient) -> None:
    with contextlib.suppress(Exception):
        await asyncio.wait_for(client.interrupt(), INTERRUPT_WAIT)


@contextlib.asynccontextmanager
async def interrupted_first(client: ClaudeSDKClient) -> AsyncIterator[None]:
    """Interrupts the turn of a cancelled run before its client closes: closed in mid-turn, Claude Code is given five
    seconds to finish it."""
    try:
        yield
    except asyncio.CancelledError:
        await interrupt(client)
        raise
