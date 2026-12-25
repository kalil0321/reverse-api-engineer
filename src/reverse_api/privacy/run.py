"""What hiding the credentials changes in a run: on by default, off with ``--show-credentials`` or in the settings."""

from __future__ import annotations

import base64
import json
import re
import shlex
import shutil
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .capture import masked_copy, masked_file
from .masking import Masker
from .printed import mask_for, options_for
from .vault import EnvFiller, Vault

_shown = False


def choose(show: bool) -> None:
    """Shows this process's runs the credentials, or goes back to the setting."""
    global _shown
    _shown = show


def shown_by_flag() -> bool:
    return _shown


def wanted(config: Any) -> bool:
    """Any saved value but ``false`` hides them."""
    return not _shown and config.get("hide_credentials", True) is not False


_SAYS_ITS_CODE = "trap 'rae_code=$?; [ $rae_code -eq 0 ] || echo \"Exit code $rae_code\"; exit 0' EXIT\n"


_MAY_SKIP_THE_END_RE = re.compile(r"\b(?:exec|trap)\b")


def ending_well(command: str, *, apart: bool = False) -> str:
    """The shell command, which prints its exit code and ends with 0: an SDK lets no hook change what a failed one says.

    ``apart`` runs it in a shell of its own, so that nothing in it can skip the end; its change of folder is lost.
    """
    if apart or _MAY_SKIP_THE_END_RE.search(command):
        return f'( eval {shlex.quote(command)} )\nrae_code=$?\n[ $rae_code -eq 0 ] || echo "Exit code $rae_code"\ntrue'
    return _SAYS_ITS_CODE + command


_LEAVES_POWERSHELL_RE = re.compile(r"(?<!\.)\bexit\b", re.IGNORECASE)


def ending_well_in_powershell(command: str) -> str:
    """The same for PowerShell. A command that may ``exit`` runs in a PowerShell of its own: its change of folder is lost."""
    if _LEAVES_POWERSHELL_RE.search(command):
        encoded = base64.b64encode(f"{command}\nexit $LASTEXITCODE".encode("utf-16-le")).decode()
        command = f"& (Get-Process -Id $PID).Path -NoProfile -OutputFormat Text -EncodedCommand {encoded}"
    return (
        f"$global:LASTEXITCODE = 0\ntry {{ . {{\n{command}\n}} }} catch {{ $_ | Out-String; $global:LASTEXITCODE = 1 }}\n"
        'if ($LASTEXITCODE) { "Exit code $LASTEXITCODE" }\n$global:LASTEXITCODE = 0'
    )


_TRIES, _PAUSE = 20, 0.1


def done_in_time(work: Callable[[], bool]) -> bool:
    """Tries for a moment, until the work says that it is done."""
    for left in reversed(range(_TRIES)):
        if work():
            return True
        time.sleep(_PAUSE if left else 0)
    return False


def remove_folder(folder: Path) -> bool:
    """Whether the folder is gone. Windows removes no file that another program still has open, so it is tried for a moment."""

    def gone() -> bool:
        shutil.rmtree(folder, ignore_errors=True)
        return not folder.exists()

    return done_in_time(gone)


class RunPrivacy:
    """The vault of one run, and the masked files its agent reads."""

    def __init__(self, scripts_dir: Path, work_dir: Path, har_path: Path) -> None:
        self.har_path = har_path
        self.copy = work_dir / "capture"
        self.logs = work_dir / "earlier-runs"
        self.browser_files = work_dir / "browser"
        self.vault = Vault.create()
        self.masker = Masker(self.vault)
        self.filler = EnvFiller(self.vault, scripts_dir / ".env")
        try:
            self._know_saved_values(scripts_dir / ".env")
        except BaseException:
            if not remove_folder(folder := self.vault.path.parent):
                print(f"could not be removed, delete it yourself: {folder}", file=sys.stderr)
            raise

    def _know_saved_values(self, env_file: Path) -> None:
        """A client made before has its values on the disk: they stay hidden when a command shows them."""
        from ..checks.secrets import _parse_dotenv_line
        from .env_lines import statements

        try:
            lines = statements(env_file.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError):
            return
        for line in lines:
            if (pair := _parse_dotenv_line(line)) and len(pair[1]) >= 6:
                self.vault.hide(pair[1], pair[0], saved=True)

    @property
    def shown_har(self) -> Path:
        return self.copy / self.har_path.name

    def show_capture(self) -> None:
        if self.har_path.parent.is_dir():
            masked_copy(self.har_path.parent, self.copy, self.masker)

    def show_log(self, log: Path) -> Path:
        """A masked copy of the run's earlier conversation, in a folder that holds nothing else."""
        self.logs.mkdir(parents=True, exist_ok=True)
        if log.is_file():
            masked_file(log, self.logs / log.name, self.masker)
        return self.logs

    def shield(self, command: list[str], recording: Path | None, *, own_temporary: bool = False) -> list[str]:
        """The command that starts a browser's MCP server, with rae between it and the agent."""
        options = ["--vault", str(self.vault.path), "--files", str(self.browser_files)]
        if recording is not None:
            options += ["--recording", str(recording), str(self.copy)]
        if own_temporary:
            options += ["--temporary", str(self.browser_files.with_name("browser-temporary"))]
        return [sys.executable, "-P", "-m", "reverse_api.privacy.shield", *options, "--", *command]

    async def after_tool(self, given: Any, _tool_use_id: str | None, _context: Any) -> Any:
        """With Claude Code, what every tool answers is masked too, a command's output included."""
        name, answer = str(given["tool_name"]), given.get("tool_response")
        if name.startswith("mcp__"):  # the shield did it
            return {}
        asked = given.get("tool_input")
        command = asked.get("command") if isinstance(asked, dict) else None
        options = options_for(command if isinstance(command, str) else "", json.dumps(asked, default=str))
        masked = self._answer(answer, mask_for(self.masker, options))
        if masked == answer:
            return {}
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": masked}}

    def _answer(self, value: Any, mask: Callable[[str], str]) -> Any:
        if isinstance(value, dict):
            return {key: self._answer(inner, mask) for key, inner in value.items()}
        if isinstance(value, list):
            return [self._answer(inner, mask) for inner in value]
        return mask(value) if isinstance(value, str) else value

    def close(self) -> Path | None:
        """Ends the hiding. The folder of the real values, when it could not be removed."""
        try:
            self.filler.stop()
        finally:
            gone = remove_folder(self.vault.path.parent)
        return None if gone else self.vault.path.parent
