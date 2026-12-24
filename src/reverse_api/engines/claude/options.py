"""The options of a Claude Agent SDK session: its environment, effort and settings."""

from __future__ import annotations

import os
import warnings
from typing import Any

from ...paths import get_config_path

# Claude Code's default auto-compaction leaves less headroom than a single
# max-size tool result (Read caps at ~25k tokens), so a large HAR read landing
# between the compact check and the next API request can jump straight past
# the hard context limit — after which every request, including the compaction
# request itself, fails with "Prompt is too long"
# (github.com/kalil0321/reverse-api-engineer issues/93).
#
# Per https://code.claude.com/docs/en/env-vars, CLAUDE_AUTOCOMPACT_PCT_OVERRIDE
# lowers the compaction threshold, but only when Claude Code compacts
# *proactively* — which for local sessions on newer models requires
# CLAUDE_CODE_AUTO_COMPACT_WINDOW to be set (otherwise compaction waits for
# the model's context limit: exactly the deadlock-prone behavior). The window
# value is capped at the model's actual context window, so a large value
# means "the model's full window" on every model. 85% keeps at least ~30k
# tokens of headroom on a 200k window.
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
_CLAUDE_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


def predates_effort(model: str | None) -> bool:
    """Haiku 4.5 came before the effort setting, so it never gets one."""
    return (model or "").startswith("claude-haiku-4")


def build_sdk_effort(model: str | None = None) -> dict[str, Any]:
    """ClaudeAgentOptions kwargs for the configured ``claude_effort``; empty keeps the model default."""
    if predates_effort(model):
        return {}
    try:
        from ...config import ConfigManager

        effort = ConfigManager(get_config_path()).get("claude_effort")
    except Exception:
        effort = None
    if effort in _CLAUDE_EFFORT_LEVELS:
        return {"effort": effort}
    if effort is not None:
        warnings.warn(
            f"claude_effort must be one of {list(_CLAUDE_EFFORT_LEVELS)}, got {effort!r}; using the model default",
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
