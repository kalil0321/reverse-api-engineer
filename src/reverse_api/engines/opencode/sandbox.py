"""What a sandboxed run on OpenCode may touch.

OpenCode has no sandbox, so rae starts a server of its own for the run, with none of the user's OpenCode settings. That
server runs the agent's commands with rae's shell (shell.mjs), which holds each one in Anthropic's Sandbox Runtime, and
asks rae before it uses any tool, a subagent's included. The server itself and the browser are outside the sandbox: the
server holds the key to the model, which the commands do not see.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any

from ...checks.secrets import reads_as_credential
from ...paths import get_app_dir
from ...system.node import install, installed_entry, trusted_which
from ..confines import Confines, fixed_part, private, resolved
from .settings import OpenCodeSetupError

SANDBOX_RUNTIME = "@anthropic-ai/sandbox-runtime@0.0.84"
_NODE = (22, 12)
_NEAR = (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24",
    "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/3", "::/96", "64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "fc00::/7",
    "fe80::/10", "ff00::/8",
)  # fmt: skip
"""This machine, its network, IPv6 forms that carry an IPv4 address, and what is no address of a site."""
_KEYS = ("ANTHROPIC_", "CLAUDE_", "AWS_", "GOOGLE_", "VERTEX_", "AZURE_", "SSH_")
_HARMLESS = ("shell", "subagent", "skill", "question", "websearch", "external_directory", "todowrite")
"""A command is held by its shell. A folder outside the run's is asked about once more, by the tool that uses it."""


def free_address() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"


def _node() -> str:
    node = trusted_which("node")
    if node is None:
        raise OpenCodeSetupError("--sandbox needs Node.js with OpenCode")
    said = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=20, check=False).stdout
    found = re.match(r"v(\d+)\.(\d+)", said)
    if not found or (int(found[1]), int(found[2])) < _NODE:
        raise OpenCodeSetupError(f"--sandbox needs Node.js {_NODE[0]}.{_NODE[1]} or later with OpenCode, not {said.strip() or 'this one'}")
    return node


def _library() -> Path:
    """Sandbox Runtime, installed the first time."""
    entry = installed_entry(SANDBOX_RUNTIME)
    if entry is None:
        install(SANDBOX_RUNTIME, wait=True)
        entry = installed_entry(SANDBOX_RUNTIME)
    if entry is None:
        raise OpenCodeSetupError(f"--sandbox could not install {SANDBOX_RUNTIME} with npm: check the network and try again")
    return entry.parent / "index.js"


class OpenCodeSandbox(Confines):
    def __init__(self, run_id: str, folders: list[Path], work_dir: Path, readable: list[Path], start_url: str | None, browser: str | None) -> None:
        super().__init__(folders, work_dir, readable, start_url)
        self.browser = browser
        self._shell = ""
        # Out of the agent's reach: its commands neither read nor write there.
        self.folder = get_app_dir() / "sandbox" / run_id

    def _start_addresses(self) -> list[str]:
        """The host the run starts at, and its addresses when it is on the user's network, which are refused otherwise."""
        if not self.start_host:
            return []
        try:
            found = {str(address[4][0]) for address in socket.getaddrinfo(self.start_host, None, type=socket.SOCK_STREAM)}
        except (OSError, UnicodeError):
            return [self.start_host]
        return [self.start_host, *sorted(f"[{address}]" if ":" in address else address for address in found if private(address))]

    def server_env(self, providers: dict[str, Any] | None = None) -> dict[str, str]:
        """The environment of the run's server. Raises when its commands could not be held."""
        node, library = _node(), _library()
        (self.folder / "config").mkdir(parents=True, exist_ok=True, mode=0o700)
        settings, shell = self.folder / "settings.json", self.folder / "bash"  # OpenCode goes by the shell's name
        temporary = self.work_dir / "tmp"
        temporary.mkdir(parents=True, exist_ok=True)
        near = {"allowedDomains": self._start_addresses(), "deniedDomains": [], "deniedResolvedAddresses": list(_NEAR)}
        held = {
            "library": str(library),
            "hidden": [name for name in os.environ if name.startswith(_KEYS) or reads_as_credential(name)],
            "env": {**self.tool_env(), "CLAUDE_CODE_TMPDIR": str(temporary)},  # the library's name for TMPDIR
            "sandbox": {"network": near, "filesystem": {**self.files(), "denyWrite": []}},
        }
        settings.write_text(json.dumps(held), encoding="utf-8")
        script = Path(__file__).with_name("shell.mjs")
        shell.write_text(f'#!/bin/sh\nexec {shlex.join([node, str(script), str(settings)])} "$@"\n', encoding="utf-8")
        shell.chmod(0o700)
        self._try(shell)
        self._shell = str(shell)
        config = {
            "shell": str(shell),
            # Asks before every tool, even one an agent of OpenCode's own is allowed.
            "policies": [{"action": "experimental.tool.auto", "resource": "*", "effect": "deny"}],
            **({"providers": providers} if providers else {}),
        }
        return {
            "XDG_CONFIG_HOME": str(self.folder / "config"),
            "OPENCODE_CONFIG_CONTENT": json.dumps(config),
            "OPENCODE_CONFIG": "",
            "OPENCODE_CONFIG_DIR": "",
            "OPENCODE_CONFIG_PROJECT_DISABLE": "1",
            "OPENCODE_DISABLE_CLAUDE_CODE": "1",
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
        }

    def _try(self, shell: Path) -> None:
        """Holds a command that does nothing: a machine that cannot hold one is told of before the model is asked."""
        try:
            done = subprocess.run([str(shell), "-c", "true"], cwd=self.cwd, capture_output=True, text=True, timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise OpenCodeSetupError(f"--sandbox could not hold a command: {type(e).__name__}") from e
        if done.returncode:
            raise OpenCodeSetupError(f"--sandbox could not hold a command: {done.stderr.strip()[-300:] or f'exit {done.returncode}'}")

    def end(self) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)

    def check(self, loaded: Any) -> None:
        """Refuses a server that goes by any settings but rae's: they could let a command out."""
        entries = loaded if isinstance(loaded, list) else []
        given = [entry.get("info") for entry in entries if isinstance(entry, dict) and entry.get("type") == "document"]
        if len(given) != 1 or not isinstance(given[0], dict) or given[0].get("shell") != self._shell or not given[0].get("policies"):
            raise OpenCodeSetupError("--sandbox: this OpenCode does not start with rae's settings alone, so nothing would hold its commands")

    def saved(self, answer: dict[str, Any]) -> None:
        """Lets the agent read an answer too long for the conversation, where OpenCode says it saved it. The names of
        these files cannot be guessed, so no other session's can be asked for."""
        data = Path(os.environ.get("XDG_DATA_HOME") or self.home / ".local" / "share") / "opencode"
        names = r"/(?:tool-output/tool_[0-9A-Za-z]{20,}(?:\.\w+)?|shell/[0-9a-f]{40}/sh_[0-9A-Za-z]{20,}\.out)"
        self.readable += [resolved(path, self.cwd) for path in re.findall(re.escape(str(data)) + names, json.dumps(answer, ensure_ascii=False))]

    async def refusal(self, action: str, resources: list[str], given: dict[str, Any] | None) -> str | None:
        """Why what OpenCode asks about is refused; None when it may go on. ``given`` is the tool's input, when it is known."""
        if action in _HARMLESS:
            return None
        if given is None:
            return f"rae cannot see what {action} is asked to do"
        path = [str(given["path"])] if given.get("path") else []
        if action == "edit":
            return self.write_refusal([*resources, *path])
        if action == "read":
            return self.read_refusal([*resources, *path])
        if action in ("glob", "grep"):
            start = path[0] if path else "."
            pattern = [str(Path(start, fixed_part(str(given.get("pattern") or ""))))] if action == "glob" else []
            return self.read_refusal([start, *pattern], below=True)
        if action == "webfetch":
            return "a sandboxed run fetches pages with curl, in the shell"  # it would follow a redirect anywhere
        if self.browser and action.startswith(f"{self.browser}_"):
            return await self.browser_refusal(action, given)
        return f"{action} is not available in a sandboxed run"
