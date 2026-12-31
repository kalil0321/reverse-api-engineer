"""What a sandboxed run of the Claude SDK may touch.

Claude Code holds the agent's commands in the system's sandbox: they write in the run's folders only, read nothing of
the home folder but these and the tools they need, and reach a new host only once rae has said yes. Reading, writing
and fetching without a command go through ``refusal`` too, by the same rules.

The browser is a program of its own, outside the sandbox. rae gives it a profile of its own, keeps the agent from
opening this machine's files or network with it, and holds it to nothing else.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from claude_agent_sdk import HookMatcher

from ...checks.secrets import reads_as_credential
from ..confines import PATH_KEYS, Confines, fixed_part, resolved
from .options import build_sdk_env, build_sdk_settings

_READS, _WRITES = ("Read", "Glob", "Grep", "LS", "NotebookRead"), ("Write", "Edit", "MultiEdit", "NotebookEdit")
_SEARCHES = ("Glob", "Grep", "LS")
_HARMLESS = (
    "Bash", "BashOutput", "KillShell", "Task", "Agent", "AskUserQuestion", "TodoWrite", "ToolSearch", "WebSearch",
    "TaskOutput", "TaskStop", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet",
)  # fmt: skip
_OWN_ENV = ("ANTHROPIC_", "CLAUDE_", "AWS_", "GOOGLE_", "VERTEX_")
"""What Claude Code signs in with: it needs them itself, and leaves them out of the commands it starts."""


def outside_env() -> dict[str, str]:
    """For the browser's server, which is outside the sandbox: npm's usual cache, not the run's empty one."""
    return {"npm_config_cache": os.environ.get("npm_config_cache") or str(Path.home() / ".npm")}


def _long_results(cwd: Path) -> Path:
    """Where Claude Code saves a tool's answer too long for the conversation, and tells the agent to read it."""
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return config / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(resolved(cwd, cwd)))


class Sandbox(Confines):
    def __init__(self, folders: list[Path], work_dir: Path, readable: list[Path], start_url: str | None, browser_servers: tuple[str, ...]) -> None:
        super().__init__(folders, work_dir, [*readable, _long_results(folders[0])], start_url)
        self.browser_servers = browser_servers

    async def _before_tool(self, given: Any, _tool_use_id: str | None, _context: Any) -> Any:
        """Claude Code runs some tools without asking, so each use is also checked here, before it."""
        refused = await self.refusal(given["tool_name"], given["tool_input"])
        if refused is None:
            return {}
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": refused}}

    def options(self) -> dict[str, Any]:
        """The session's options that hold it. None of the user's own Claude Code settings joins them: these could
        let a command out."""
        hidden = {name: "" for name in os.environ if reads_as_credential(name) and not name.startswith(_OWN_ENV)}
        return {
            **build_sdk_settings(own=False),
            "permission_mode": "default",
            "cwd": str(self.cwd),
            "hooks": {"PreToolUse": [HookMatcher(hooks=[self._before_tool])]},
            "sandbox": {
                "enabled": True,
                "failIfUnavailable": True,
                "autoAllowBashIfSandboxed": True,
                "allowUnsandboxedCommands": False,
                "filesystem": self.files(),
            },
            "env": {
                **build_sdk_env(),
                **hidden,
                "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1",
                **self.tool_env(),
            },
        }

    async def refusal(self, tool: str, given: dict[str, Any]) -> str | None:
        """Why this use of a tool is refused; None when it may go on. A tool rae does not know is refused."""
        if tool == "SandboxNetworkAccess":
            return await self.host_refusal(given.get("host"))
        if given.get("dangerouslyDisableSandbox"):
            return "commands stay in the sandbox"
        paths = [str(given[key]) for key in PATH_KEYS if given.get(key)]
        if tool in _WRITES:
            return self.write_refusal(paths)
        if tool in _READS:
            if tool == "Glob" and given.get("pattern"):
                paths.append(str(Path(str(given.get("path") or "."), fixed_part(str(given["pattern"])))))
            return self.read_refusal(paths, below=tool in _SEARCHES)
        if tool == "WebFetch":
            return await self.url_refusal(given.get("url"))
        server = tool.split("__")[1] if tool.startswith("mcp__") and tool.count("__") >= 2 else None
        if server == "verification" or tool in _HARMLESS:
            return None
        if server in self.browser_servers:
            return await self.browser_refusal(tool, given)
        return f"{tool} is not available in a sandboxed run"
