"""A run's id, its time and the name of its folder."""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import datetime

from ..engines.claude.options import build_sdk_settings
from ..paths import get_config_path
from ..system.processes import SDK_MAX_BUFFER_SIZE


def generate_folder_name(prompt: str, sdk: str | None = None, show_progress: bool = True, wanted: Callable[[], bool] = lambda: True) -> str:
    """Generate a clean folder name from a prompt.

    A Claude run asks Haiku, on the provider the run already sends its prompt to. Every other SDK, and any
    failure, slugifies the prompt, so naming never sends it anywhere else.

    Args:
        prompt: The task prompt to generate a folder name for
        sdk: The SDK to use ("opencode", "claude", "copilot", "cursor", "codex", or "hermes"). If None, checks config.
        show_progress: A spinner while the model answers, for a caller that waits for it.
    """
    from rich.console import Console
    from rich.status import Status

    # Get SDK from config if not provided
    if sdk is None:
        try:
            from ..config import ConfigManager

            config_manager = ConfigManager(get_config_path())
            sdk = config_manager.get("sdk", "claude")
        except Exception:
            sdk = "claude"

    import asyncio

    try:
        # Check if event loop is already running (e.g., called from async context)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None:
            # Already in async context, use fallback to avoid nested asyncio.run
            return _slugify(prompt)

        if sdk != "claude":
            return _slugify(prompt)

        from contextlib import nullcontext

        from ..repl.ledger import active

        # The full-screen session has its own activity line; a rich spinner would only add noise to it.
        console = Console()
        quiet = active() or not show_progress
        spinner = nullcontext() if quiet else Status(" [dim]generating folder name...[/dim]", console=console, spinner="dots", spinner_style="dim")
        with spinner:
            return asyncio.run(_generate_folder_name_in_time(prompt, wanted))
    except Exception:
        pass

    # Fallback: simple slugify
    return _slugify(prompt)


async def _generate_folder_name_in_time(prompt: str, wanted: Callable[[], bool]) -> str:
    import asyncio

    return await asyncio.wait_for(_generate_folder_name_async(prompt, wanted), FOLDER_NAME_WAIT)


async def _generate_folder_name_async(prompt: str, wanted: Callable[[], bool] = lambda: True) -> str:
    """Async helper to generate folder name using Claude Agent SDK."""
    import asyncio
    import logging

    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeAgentOptions,
        ClaudeSDKClient,
        TextBlock,
    )

    # Suppress claude_agent_sdk logs
    logging.getLogger("claude_agent_sdk").setLevel(logging.WARNING)
    logging.getLogger("claude_agent_sdk._internal.transport.subprocess_cli").setLevel(logging.WARNING)

    options = ClaudeAgentOptions(
        max_buffer_size=SDK_MAX_BUFFER_SIZE,
        allowed_tools=[],  # No tools needed for simple text generation
        permission_mode="dontAsk",
        model="claude-haiku-5-5",
        effort="low",  # a folder name needs no reasoning
        **build_sdk_settings(),
    )

    from ..engines.claude.stopping import interrupt
    from ..prompts import FOLDER_NAME_PROMPT

    async def answer(client: ClaudeSDKClient) -> str:
        folder_name = ""
        async for message in client.receive_response():
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock):
                        folder_name = block.text.strip().lower()
                        break
        return folder_name

    async with ClaudeSDKClient(options=options) as client:
        if not wanted():  # stopped while the SDK started: nothing is asked, nor paid for
            return _slugify(prompt)
        await client.query(FOLDER_NAME_PROMPT.format(prompt=prompt))
        reading = asyncio.ensure_future(answer(client))
        try:
            while not reading.done():
                await asyncio.wait({reading}, timeout=0.1)
                if not (reading.done() or wanted()):  # stopped since: the client still closes its own way
                    await interrupt(client)
                    return _slugify(prompt)
            folder_name = reading.result()
        finally:
            reading.cancel()
            await asyncio.gather(reading, return_exceptions=True)  # over before the client closes

    # Clean up the name to be filesystem-safe
    name = re.sub(r"[^a-z0-9_]", "_", folder_name)
    name = re.sub(r"_+", "_", name)  # Collapse multiple underscores
    name = name.strip("_")[:50]  # Limit length

    return name if name else _slugify(prompt)


FOLDER_NAME_WAIT = 15.0  # seconds a model gets to name a folder


_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"{device}{n}" for device in ("COM", "LPT") for n in range(1, 10))}


def safe_folder_name(name: str, run_id: str) -> str:
    """``name``, or ``run_<id>`` when the prompt left nothing usable: no ASCII letter or digit, or a name Windows
    keeps for a device."""
    if not name.strip("_") or name.upper() in _WINDOWS_RESERVED:
        return f"run_{run_id}"
    return name


def _slugify(text: str) -> str:
    """Simple slugify fallback - converts text to a filesystem-safe name."""
    text = text.lower()
    # Trim before collapsing whitespace: an edge space or stripped punctuation would otherwise become an
    # underscore that both shows up in the folder name and takes one of the three word slots.
    text = re.sub(r"[^a-z0-9\s]", "", text).strip()
    text = re.sub(r"\s+", "_", text)
    words = text.split("_")[:3]  # Take first 3 words
    return "_".join(words)[:50]


def generate_run_id() -> str:
    """Generate a unique run ID using a short UUID format."""
    return uuid.uuid4().hex[:12]


def get_timestamp() -> str:
    """Get current timestamp in ISO format."""
    return datetime.now().isoformat()
