"""A tool call in a few words, as the session shows it."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..ui.inputs import TYPING_TOOLS, shown_command
from .view import VERB_COL

# Tools that are plumbing for the agent, not steps worth showing.
HIDDEN_TOOLS = {"ToolSearch", "AskUserQuestion", "report_intent"}

# The agent's task list shows as the plan, not as steps. These tools write all of it at once...
PLAN_TOOLS = {"TodoWrite", "update_plan"}

# ...and these, Claude Code's, one task at a time, by the id TaskCreate's result gives.
TASK_TOOLS = {"TaskCreate", "TaskUpdate", "TaskList", "TaskGet"}

LOOK_TOOLS = {"take_snapshot", "browser_snapshot", "take_screenshot", "browser_take_screenshot"}


# Other SDKs' names for Claude Code's tools: OpenCode's, Copilot's and Cursor's.
ALIASES = {
    "bash": "Bash",
    "shell": "Bash",
    "read": "Read",
    "view": "Read",
    "write": "Write",
    "create": "Write",
    "edit": "Edit",
    "glob": "Glob",
    "grep": "Grep",
    "webfetch": "WebFetch",
    "websearch": "WebSearch",
    "todowrite": "TodoWrite",
    "todo_write": "TodoWrite",
    "write_todos": "TodoWrite",
    "update_todos": "TodoWrite",
    "updateTodos": "TodoWrite",
    "Agent": "Task",
    "task": "Task",
    "question": "AskUserQuestion",
}


# OpenCode prefixes an MCP server's tools with the server's name, which rae makes per session: playwright-ses_4f2a…_.
# OpenCode names a browser tool after its server, registered under the run's id: playwright-<run id>_browser_navigate.
OPENCODE_MCP = re.compile(r"^(?:playwright|chrome-devtools)-(?:ses_[A-Za-z0-9]+_|[0-9a-f]{12}(?:-\d+-[0-9a-f]{6})?_)?")

# The arguments that best say what a tool we have no wording for works on, most telling first.
TARGET_KEYS = ("url", "file_path", "filePath", "path", "query", "pattern", "command", "description", "name", "id")


def short_name(tool_name: str) -> str:
    """mcp__chrome-devtools__navigate_page reads as navigate_page, and each SDK's name for a tool as Claude Code's."""
    if tool_name.startswith("mcp__"):
        parts = tool_name.split("__", 2)
        if len(parts) == 3:
            tool_name = parts[2]
    tool_name = OPENCODE_MCP.sub("", tool_name)
    return ALIASES.get(tool_name, tool_name)


def first_line(value: Any, limit: int = 80) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def describe_other(name: str, args: dict[str, Any]) -> tuple[str, str, str, str | None, str | None]:
    """A tool rae has no wording for: its name as the verb, cut to the column, and its most telling argument."""
    words = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name.removeprefix("browser_")).replace("_", " ").lower().split() or ["tool"]
    verb, rest = (" ".join(words), []) if len(" ".join(words)) <= VERB_COL else (words[0][:VERB_COL], words[1:])
    values = [args[k] for k in TARGET_KEYS if isinstance(args.get(k), (str, int, float)) and not isinstance(args.get(k), bool)]
    values = values or [v for v in args.values() if isinstance(v, (int, float)) and not isinstance(v, bool)]
    shown = first_line(values[0]) if values else ", ".join(args)  # any other text can be what the agent typed
    target = " · ".join(part for part in (" ".join(rest), shown) if part)
    return verb, first_line(target), "other", None, None


def patched_files(args: dict[str, Any]) -> list[str]:
    patch = str(args.get("patchText") or args.get("patch") or args.get("input") or "")
    return re.findall(r"^\*\*\* (?:Add|Update|Delete) File: (.+?)\s*$", patch, re.M)


def describe_browser(name: str, args: dict[str, Any]) -> tuple[str, str, str, str | None, str | None] | None:
    """The browser tools of Chrome DevTools MCP and Playwright MCP, as steps; None for any other tool."""
    url = args.get("url") if isinstance(args.get("url"), str) else None
    if name in ("navigate_page", "browser_navigate", "new_page"):
        return "navigate", first_line(url or args.get("type") or "page"), "read", url, None
    if name == "browser_navigate_back":
        return "navigate", "back", "read", None, None
    if name in ("list_network_requests", "browser_network_requests"):
        types = args.get("resourceTypes")
        return "network", ", ".join(types) if isinstance(types, list) and types else "all requests", "read", None, None
    if name == "get_network_request":
        return "request", f"#{args.get('reqid', '?')}", "read", None, None
    if name in LOOK_TOOLS:
        return "look", "screenshot" if "screenshot" in name else "page structure", "read", None, None
    if name in ("click", "browser_click", "hover", "browser_hover"):
        return "click", first_line(args.get("element") or args.get("uid") or args.get("ref") or "element"), "read", None, None
    if name in ("press_key", "browser_press_key"):
        return "type", first_line(args.get("key") or "a key"), "read", None, None
    if name in TYPING_TOOLS:
        # What the agent types can be a password: the step names the field, never the text.
        field = args.get("element") or args.get("uid") or args.get("ref") or ("a form" if name.endswith("fill_form") else "a field")
        return "type", first_line(field), "read", None, None
    if name in ("evaluate_script", "browser_evaluate", "browser_run_code", "browser_run_code_unsafe"):
        return "script", first_line(args.get("function") or args.get("script") or args.get("code") or "page script"), "read", None, None
    if name in ("wait_for", "browser_wait_for"):
        return "wait", first_line(args.get("text") or args.get("time") or "page"), "read", None, None
    if name in ("list_pages", "select_page", "close_page", "browser_tabs", "browser_close"):
        return "tabs", name.replace("_", " "), "read", None, None
    if name == "browser_install":
        return "install", "browser", "other", None, None
    return None


def describe(name: str, args: dict[str, Any]) -> tuple[str, str, str, str | None, str | None] | None:
    """(verb, target, kind, url, path) for a tool call, or None when the call is not worth a step."""
    if name in HIDDEN_TOOLS or name in PLAN_TOOLS or name in TASK_TOOLS:
        return None
    if name == "mcp" and isinstance(args.get("toolName"), str):
        # Cursor calls every MCP tool through this one, with the real tool and its arguments inside.
        inner = args.get("args")
        return describe(short_name(args["toolName"]), inner if isinstance(inner, dict) else {})
    if (browser := describe_browser(name, args)) is not None:
        return browser
    url = args.get("url") if isinstance(args.get("url"), str) else None
    path = args.get("file_path") or args.get("filePath") or args.get("path")
    path = path if isinstance(path, str) else None
    if name == "report_client_verified":
        return "verified", first_line(args.get("summary") or "the client ran on the live site"), "other", None, None
    if name == "Write":
        return "write", Path(path).name if path else "file", "write", None, path
    if name in ("Edit", "MultiEdit"):
        return "edit", Path(path).name if path else "file", "write", None, path
    if name == "apply_patch":
        files = patched_files(args)
        more = f" +{len(files) - 1}" if len(files) > 1 else ""
        return "edit", f"{Path(files[0]).name}{more}" if files else "files", "write", None, files[0] if files else None
    if name == "Read":
        return "read", Path(path).name if path else "file", "read", None, path
    if name == "Bash":
        return "run", first_line(shown_command(str(args.get("command") or args.get("description") or "command"))), "run", None, None
    if name in ("Glob", "Grep"):
        return "search", first_line(args.get("pattern") or args.get("globPattern") or args.get("query") or ""), "read", None, None
    if name == "readLints":
        paths = args.get("paths")
        names = [Path(str(p)).name for p in paths] if isinstance(paths, list) else []
        return "lint", ", ".join(names) or "workspace", "read", None, None
    if name == "Task":
        return "subagent", first_line(args.get("description") or args.get("prompt") or "task"), "other", None, None
    if name == "WebFetch":
        return "fetch", first_line(url or ""), "read", url, None
    if name == "WebSearch":
        return "search", first_line(args.get("query") or ""), "read", None, None
    return describe_other(name, args)
