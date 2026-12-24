"""What a sandboxed run of the Claude SDK may touch.

Claude Code holds the agent's commands in the system's sandbox: they write in the run's folders only, read nothing of
the home folder but these and the tools they need, and reach a new host only once rae has said yes. Reading, writing
and fetching without a command go through ``refusal`` too, by the same rules.

The browser is a program of its own, outside the sandbox. rae gives it a profile of its own, keeps the agent from
opening this machine's files or network with it, and holds it to nothing else.
"""

from __future__ import annotations

import asyncio
import ipaddress
import itertools
import os
import re
import shutil
import socket
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from claude_agent_sdk import HookMatcher

from ...checks.secrets import reads_as_credential
from ...paths import get_app_dir
from .options import build_sdk_env, build_sdk_settings

# Where the tools a client is written with live in a home folder. None of them keeps a credential.
_TOOL_DIRS = (
    ".local/bin", ".local/share/uv", ".pyenv", ".nvm", ".volta/bin", ".volta/tools", ".fnm", ".bun/bin", ".rustup",
    ".cargo/bin", "go/pkg", ".deno/bin", ".sdkman/candidates", ".rbenv", ".asdf/installs", ".asdf/shims",
)  # fmt: skip
_READS, _WRITES = ("Read", "Glob", "Grep", "LS", "NotebookRead"), ("Write", "Edit", "MultiEdit", "NotebookEdit")
_SEARCHES = ("Glob", "Grep", "LS")
_HARMLESS = (
    "Bash", "BashOutput", "KillShell", "Task", "Agent", "AskUserQuestion", "TodoWrite", "ToolSearch", "WebSearch",
    "TaskOutput", "TaskStop", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet",
)  # fmt: skip
_RUNS_CODE = ("run_code", "install_extension", "browser_connect")
"""Browser tools that reach past the page, into the program that drives the browser or another browser."""
_PATH_KEYS = ("file_path", "path", "notebook_path", "filePath", "filename")
_OWN_ENV = ("ANTHROPIC_", "CLAUDE_", "AWS_", "GOOGLE_", "VERTEX_")
"""What Claude Code signs in with: it needs them itself, and leaves them out of the commands it starts."""


def outside_env() -> dict[str, str]:
    """For the browser's server, which is outside the sandbox: npm's usual cache, not the run's empty one."""
    return {"npm_config_cache": os.environ.get("npm_config_cache") or str(Path.home() / ".npm")}


def _resolved(path: str | Path, base: Path) -> Path:
    path = Path(path).expanduser()
    return Path(os.path.realpath(path if path.is_absolute() else base / path))


def _fixed_part(pattern: str) -> str:
    """The folder a glob pattern starts from, before its first wildcard."""
    parts = Path(pattern).expanduser().parts
    return str(Path(*itertools.takewhile(lambda part: not set(part) & set("*?[{"), parts)))


def _private(address: str) -> bool:
    ip = ipaddress.ip_address(address.partition("%")[0])
    mapped = getattr(ip, "ipv4_mapped", None)
    return not (mapped or ip).is_global


class Sandbox:
    def __init__(self, folders: list[Path], work_dir: Path, readable: list[Path], start_url: str | None, browser_servers: tuple[str, ...]) -> None:
        self.cwd = folders[0]
        self.home = Path(os.path.realpath(Path.home()))
        self.work_dir = _resolved(work_dir, self.cwd)
        self.writable = [_resolved(folder, self.cwd) for folder in [*folders, work_dir]]
        programs = [Path(found).resolve().parent for name in ("node", "uv", "python3") if (found := shutil.which(name))]
        npm = [folder.parent / "lib" / "node_modules" for folder in programs]
        tools = [*(self.home / name for name in _TOOL_DIRS), Path(sys.prefix), Path(sys.base_prefix), *programs, *npm]
        opened = [_resolved(path, self.cwd) for path in [*readable, *tools, self._long_results()]]
        # A tool installed right in the home folder must not open all of it.
        self.readable = [*self.writable, *(path for path in opened if not self.home.is_relative_to(path))]
        # The settings and past runs of rae, which RAE_HOME can put elsewhere. /proc shows Claude Code's own environment.
        self.hidden = [self.home, _resolved(get_app_dir(), self.cwd), _resolved("/proc", self.cwd)]
        self.start_host = (urlsplit(start_url).hostname or "").rstrip(".").lower() if start_url else ""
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
        caches = self.work_dir / "caches"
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
                "filesystem": {
                    "denyRead": [str(path) for path in self.hidden[:2]],
                    "allowRead": [str(path) for path in self.readable],
                    "allowWrite": [str(path) for path in self.writable],
                },
            },
            "env": {
                **build_sdk_env(),
                **hidden,
                "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1",
                "UV_CACHE_DIR": str(caches / "uv"),
                "PIP_CACHE_DIR": str(caches / "pip"),
                "npm_config_cache": str(caches / "npm"),
                "NODE_USE_ENV_PROXY": "1",  # the way out is a proxy, which Node ignores otherwise
            },
        }

    def _may_read(self, path: str, *, below: bool) -> bool:
        """``below`` is for a search, which also reads what the folder holds."""
        real = _resolved(path, self.cwd)
        if any(real.is_relative_to(folder) for folder in self.readable):
            return True
        return not any(real.is_relative_to(folder) or (below and folder.is_relative_to(real)) for folder in self.hidden)

    def _may_write(self, path: str) -> bool:
        return any(_resolved(path, self.cwd).is_relative_to(folder) for folder in self.writable)

    def _long_results(self) -> Path:
        """Where Claude Code saves a tool's answer too long for the conversation, and tells the agent to read it."""
        config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or self.home / ".claude")
        return config / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(_resolved(self.cwd, self.cwd)))

    async def host_refusal(self, host: Any) -> str | None:
        """The site and the public internet are open; this machine and its network are not, unless the run starts there."""
        name = str(host or "").strip("[]").rstrip(".").lower()
        if name and name == self.start_host:
            return None
        try:
            found = await asyncio.get_running_loop().getaddrinfo(name, None, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError):
            return f"{name or 'this host'} has no address"
        if any(_private(str(address[4][0])) for address in found):
            return f"{name} is on this machine or its network, which a sandboxed run does not reach"
        return None

    async def _url_refusal(self, url: Any) -> str | None:
        try:
            parts = urlsplit(str(url))
            scheme, host = parts.scheme.lower(), parts.hostname
        except ValueError:
            return "this address cannot be read"
        if str(url) == "about:blank":
            return None
        if scheme not in ("", "http", "https"):
            return f"a sandboxed run opens http and https addresses, not {scheme}:"
        return await self.host_refusal(host or urlsplit(f"//{url}").hostname)

    async def refusal(self, tool: str, given: dict[str, Any]) -> str | None:
        """Why this use of a tool is refused; None when it may go on. A tool rae does not know is refused."""
        if tool == "SandboxNetworkAccess":
            return await self.host_refusal(given.get("host"))
        if given.get("dangerouslyDisableSandbox"):
            return "commands stay in the sandbox"
        paths = [str(given[key]) for key in _PATH_KEYS if given.get(key)]
        if tool in _WRITES:
            outside = next((path for path in paths if not self._may_write(path)), None)
            return f"{outside} is outside this run's folders: write in {self.cwd} or {self.work_dir}" if outside or not paths else None
        if tool in _READS:
            if tool == "Glob" and given.get("pattern"):
                paths.append(str(Path(str(given.get("path") or "."), _fixed_part(str(given["pattern"])))))
            hidden = next((path for path in paths if not self._may_read(path, below=tool in _SEARCHES)), None)
            return f"{hidden} is not among the files a sandboxed run may read" if hidden else None
        if tool == "WebFetch":
            return await self._url_refusal(given.get("url"))
        server = tool.split("__")[1] if tool.startswith("mcp__") and tool.count("__") >= 2 else None
        if server == "verification" or tool in _HARMLESS:
            return None
        if server in self.browser_servers:
            if any(name in tool for name in _RUNS_CODE):
                return f"{tool} acts outside the page, which a sandboxed run does not do"
            files = [str(path) for path in [*paths, *(given.get("paths") or [])]]
            if outside := next((path for path in files if not self._may_write(path)), None):
                return f"{outside} is outside this run's folders"
            return await self._url_refusal(given["url"]) if given.get("url") else None
        return f"{tool} is not available in a sandboxed run"
