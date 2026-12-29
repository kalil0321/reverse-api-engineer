"""What the agent of a sandboxed run may touch, whatever its engine: the run's folders, the tools it needs, public sites."""

from __future__ import annotations

import asyncio
import ipaddress
import itertools
import os
import shutil
import socket
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..paths import get_app_dir

# Where the tools a client is written with live in a home folder. None of them keeps a credential.
_TOOL_DIRS = (
    ".local/bin", ".local/share/uv", ".pyenv", ".nvm", ".volta/bin", ".volta/tools", ".fnm", ".bun/bin", ".rustup",
    ".cargo/bin", "go/pkg", ".deno/bin", ".sdkman/candidates", ".rbenv", ".asdf/installs", ".asdf/shims",
)  # fmt: skip
_RUNS_CODE = ("run_code", "install_extension", "browser_connect")
"""Browser tools that reach past the page, into the program that drives the browser or another browser."""
PATH_KEYS = ("file_path", "path", "notebook_path", "filePath", "filename")


def resolved(path: str | Path, base: Path) -> Path:
    path = Path(path).expanduser()
    return Path(os.path.realpath(path if path.is_absolute() else base / path))


def fixed_part(pattern: str) -> str:
    """The folder a glob pattern starts from, before its first wildcard."""
    parts = Path(pattern).expanduser().parts
    return str(Path(*itertools.takewhile(lambda part: not set(part) & set("*?[{"), parts)))


def private(address: str) -> bool:
    ip = ipaddress.ip_address(address.partition("%")[0])
    mapped = getattr(ip, "ipv4_mapped", None)
    return not (mapped or ip).is_global


class Confines:
    def __init__(self, folders: list[Path], work_dir: Path, readable: list[Path], start_url: str | None) -> None:
        self.cwd = folders[0]
        self.home = Path(os.path.realpath(Path.home()))
        self.work_dir = resolved(work_dir, self.cwd)
        self.writable = [resolved(folder, self.cwd) for folder in [*folders, work_dir]]
        programs = [Path(found).resolve().parent for name in ("node", "uv", "python3") if (found := shutil.which(name))]
        npm = [folder.parent / "lib" / "node_modules" for folder in programs]
        tools = [*(self.home / name for name in _TOOL_DIRS), Path(sys.prefix), Path(sys.base_prefix), *programs, *npm]
        opened = [resolved(path, self.cwd) for path in [*readable, *tools]]
        # A tool installed right in the home folder must not open all of it.
        self.readable = [*self.writable, *(path for path in opened if not self.home.is_relative_to(path))]
        # The settings and past runs of rae, which RAE_HOME can put elsewhere. /proc shows the engine's own environment.
        self.hidden = [self.home, resolved(get_app_dir(), self.cwd), resolved("/proc", self.cwd)]
        self.start_host = (urlsplit(start_url).hostname or "").rstrip(".").lower() if start_url else ""

    def tool_env(self) -> dict[str, str]:
        """For the agent's commands: caches they may write, and Node through the proxy, which it ignores otherwise."""
        caches = self.work_dir / "caches"
        return {
            "UV_CACHE_DIR": str(caches / "uv"),
            "PIP_CACHE_DIR": str(caches / "pip"),
            "npm_config_cache": str(caches / "npm"),
            "NODE_USE_ENV_PROXY": "1",
        }

    def files(self) -> dict[str, list[str]]:
        """The same rules, as the system's sandbox takes them."""
        return {
            "denyRead": [str(path) for path in self.hidden[:2]],
            "allowRead": [str(path) for path in self.readable],
            "allowWrite": [str(path) for path in self.writable],
        }

    def may_read(self, path: str, *, below: bool) -> bool:
        """``below`` is for a search, which also reads what the folder holds."""
        real = resolved(path, self.cwd)
        if any(real.is_relative_to(folder) for folder in self.readable):
            return True
        return not any(real.is_relative_to(folder) or (below and folder.is_relative_to(real)) for folder in self.hidden)

    def may_write(self, path: str) -> bool:
        return any(resolved(path, self.cwd).is_relative_to(folder) for folder in self.writable)

    def read_refusal(self, paths: list[str], *, below: bool = False) -> str | None:
        hidden = next((path for path in paths if not self.may_read(path, below=below)), None)
        return f"{hidden} is not among the files a sandboxed run may read" if hidden else None

    def write_refusal(self, paths: list[str]) -> str | None:
        outside = next((path for path in paths if not self.may_write(path)), None)
        return f"{outside} is outside this run's folders: write in {self.cwd} or {self.work_dir}" if outside or not paths else None

    async def host_refusal(self, host: Any) -> str | None:
        """The site and the public internet are open; this machine and its network are not, unless the run starts there."""
        name = str(host or "").strip("[]").rstrip(".").lower()
        if name and name == self.start_host:
            return None
        try:
            found = await asyncio.get_running_loop().getaddrinfo(name, None, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError):
            return f"{name or 'this host'} has no address"
        if any(private(str(address[4][0])) for address in found):
            return f"{name} is on this machine or its network, which a sandboxed run does not reach"
        return None

    async def url_refusal(self, url: Any) -> str | None:
        raw = str(url)
        try:
            parts = urlsplit(raw)
            scheme = parts.scheme.lower()
        except ValueError:
            return "this address cannot be read"
        if raw == "about:blank":
            return None
        if scheme not in ("", "http", "https"):
            return f"a sandboxed run opens http and https addresses, not {scheme}:"
        head = raw.split("#", 1)[0].split("?", 1)[0]
        candidates = (raw, head.replace("\\", "/")) if "\\" in head else (raw,)
        hosts: list[str] = []
        for candidate in candidates:
            try:
                parsed = urlsplit(candidate)
                host = parsed.hostname or urlsplit(f"//{candidate}").hostname
            except ValueError:
                return "this address cannot be read"
            if host and host not in hosts:
                hosts.append(host)
        for host in hosts or [""]:
            if reason := await self.host_refusal(host):
                return reason
        return None

    async def browser_refusal(self, tool: str, given: dict[str, Any]) -> str | None:
        """Why this use of a browser tool is refused. The browser itself is outside the sandbox."""
        if any(name in tool for name in _RUNS_CODE):
            return f"{tool} acts outside the page, which a sandboxed run does not do"
        files = [str(path) for path in [*(given[key] for key in PATH_KEYS if given.get(key)), *(given.get("paths") or [])]]
        if outside := next((path for path in files if not self.may_write(path)), None):
            return f"{outside} is outside this run's folders"
        return await self.url_refusal(given["url"]) if given.get("url") else None
