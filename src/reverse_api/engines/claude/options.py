"""The options of a Claude Agent SDK session: its environment, effort and settings."""

from __future__ import annotations

import os
import warnings
from typing import Any

from ...paths import get_config_path
from ..effort import LEVELS, claude_level, levels_of

# Compact early: a large read of the capture can otherwise jump past the context limit, after which every request
# fails, the compaction itself included. The percentage only counts when a window is set, and the window is capped at
# the model's own, so this value means "all of it" on every model. https://code.claude.com/docs/en/env-vars
AUTOCOMPACT_PCT = "85"
AUTOCOMPACT_WINDOW = "1000000"

# Substrings (lowercase) identifying the API's context-window-exhausted
# errors as surfaced through the CLI's result message.
_CONTEXT_OVERFLOW_MARKERS = (
    "prompt is too long",
    "conversation too long",
    "exceed context limit",
)


def build_sdk_env() -> dict[str, str]:
    """Environment overrides for Claude Agent SDK subprocesses.

    The SDK merges these on top of os.environ, so compaction variables the
    user set explicitly win over our defaults. CLAUDECODE is cleared so the
    CLI doesn't think it's nested inside another Claude Code session.
    """
    env = {"CLAUDECODE": ""}
    if "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in os.environ:
        env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = AUTOCOMPACT_WINDOW
    if "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE" not in os.environ:
        env["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] = AUTOCOMPACT_PCT
    if "MCP_TIMEOUT" not in os.environ:
        env["MCP_TIMEOUT"] = "90000"  # ms: a browser server can be slow to start on a busy machine, or on its first download
    return env


_CLAUDE_SETTING_SOURCES = ("user", "project", "local")


def predates_effort(model: str | None) -> bool:
    """Haiku 4.5 came before the effort setting, so it never gets one."""
    return not levels_of("claude", model or "")


def build_sdk_effort(model: str | None = None) -> dict[str, Any]:
    """ClaudeAgentOptions kwargs for the configured ``claude_effort``; empty keeps the model default."""
    if predates_effort(model):
        return {}
    try:
        from ...config import ConfigManager

        effort = ConfigManager(get_config_path()).get("claude_effort")
    except Exception:
        effort = None
    if effort in LEVELS["claude"]:
        level = claude_level(model, effort)
        if level != effort:
            warnings.warn(f"claude_effort {effort} does not work with {model}, using {level}", stacklevel=2)
        return {"effort": level}
    if effort is not None:
        warnings.warn(
            f"claude_effort must be one of {list(LEVELS['claude'])}, got {effort!r}, using the model default",
            stacklevel=2,
        )
    return {}


def build_sdk_settings(own: bool = True) -> dict[str, Any]:
    """ClaudeAgentOptions kwargs selecting which Claude Code settings the session loads.

    Isolated by default: no filesystem settings and only the MCP servers RAE
    passes, so the user's CLAUDE.md, hooks, plugins, MCP servers and permission
    rules cannot change the agent. The ``claude_setting_sources`` config key
    opts back into those layers; invalid values keep the session isolated. ``own=False`` never loads them.
    """
    try:
        from ...config import ConfigManager

        sources = ConfigManager(get_config_path()).get("claude_setting_sources") if own else None
    except Exception:
        sources = None
    if isinstance(sources, list) and sources and all(s in _CLAUDE_SETTING_SOURCES for s in sources):
        return {"setting_sources": list(sources)}
    if sources not in (None, []):
        warnings.warn(
            f"claude_setting_sources must list some of {list(_CLAUDE_SETTING_SOURCES)}, got {sources!r}; "
            "the Claude session stays isolated",
            stacklevel=2,
        )
    # Claude Code still reads ~/.claude.json in isolation. A saved opt-out
    # would make the proactive thresholds in build_sdk_env() ineffective.
    return {
        "setting_sources": [],
        "strict_mcp_config": True,
        "settings": '{"autoCompactEnabled": true}',
    }


def is_context_overflow_error(message: str) -> bool:
    """Return True if an SDK error message means the context window overflowed.

    Once this happens the session is unrecoverable: the conversation itself
    exceeds the model's context limit, so every subsequent request (including
    auto-compaction) fails with the same error.
    """
    lowered = message.lower()
    return any(marker in lowered for marker in _CONTEXT_OVERFLOW_MARKERS)
