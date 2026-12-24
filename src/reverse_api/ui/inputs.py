"""What the terminal may show of a tool call. The text typed in a page with a tool made for it is left out: it can be a
password. A script the agent writes, and what a shell command answers, are shown as they are."""

from __future__ import annotations

import json
import re
from typing import Any

from rich.markup import escape

_SHOWN = ("url", "path", "file_path", "command", "query", "pattern", "browserTab", "tabId")
"""The arguments of an MCP tool whose value may be shown."""

TYPING_TOOLS = ("fill", "fill_form", "type_text", "browser_type", "browser_fill_form", "browser_press_sequentially")

_SHELL_TYPING = re.compile(r"""[\s"'](?:fill|type|inserttext)\s""")


def types_text(tool_name: str) -> bool:
    """Whether the tool types in the page, under any SDK's name for it."""
    return re.split(r"__|[./:]", tool_name)[-1].endswith(TYPING_TOOLS)


def shown_command(command: str) -> str:
    """The shell command, cut where agent-browser starts to type: what follows may be the text, however it is quoted."""
    start = command.find("agent-browser")
    typing = _SHELL_TYPING.search(command, start) if start >= 0 else None
    return f"{command[: typing.end()].rstrip()} …" if typing else command


def mcp_summary(given: dict[str, Any]) -> str:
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
