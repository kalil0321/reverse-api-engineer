"""One line on what an MCP tool was given, shared by the terminal displays."""

from __future__ import annotations

import json
from typing import Any

from rich.markup import escape

_SHOWN = ("url", "path", "file_path", "command", "query", "pattern", "browserTab", "tabId")
"""Arguments whose value may be shown. Any other can be what the agent typed in a form, a password included."""


def summary(given: dict[str, Any]) -> str:
    """The first argument that may be shown, else the names of the arguments alone."""
    nested = given.get("arguments")
    if isinstance(nested, str) and nested.strip().startswith("{"):
        try:
            nested = json.loads(nested)
        except json.JSONDecodeError:
            nested = None
    for arguments in (given, nested):
        if not isinstance(arguments, dict):
            continue
        for key in _SHOWN:
            value = arguments.get(key)
            if isinstance(value, str) and value.strip():
                text = value.replace("\n", " ").strip()
                return f"[dim]{key}[/dim] [dim]{escape(text[:72])}{'…' if len(text) > 72 else ''}[/dim]"
    names = ", ".join(str(name) for name in (nested if isinstance(nested, dict) else given))
    return f"[dim]{escape(names[:87])}{'…' if len(names) > 87 else ''}[/dim]" if names else ""
