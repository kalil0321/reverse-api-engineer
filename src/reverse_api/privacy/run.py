"""What hiding the credentials changes in a run: on by default, off with ``--show-credentials`` or in the settings."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .capture import masked_copy, masked_file
from .masking import Masker
from .printed import mask_for, options_for
from .vault import EnvFiller, Vault, in_every_text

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
_ENDS_SESSION_RE = re.compile(r"(?:^|[;&|\n])\s*(?:exit|exec|trap)\b")


def ends_session(command: str) -> bool:
    """Whether Copilot needs a separate shell so it can run the next command."""
    return _ENDS_SESSION_RE.search(command) is not None


def _background(command: str) -> bool:
    if "&" not in command:
        return False
    words = shlex.shlex(command, posix=True, punctuation_chars="&|<>")
    words.whitespace_split = True
    try:
        return "&" in words
    except ValueError:
        return False


def ending_well(command: str, *, apart: bool = False) -> str:
    """The shell command, which prints its exit code and ends with 0: an SDK lets no hook change what a failed one says.

    ``apart`` runs it in a shell of its own, so that nothing in it can skip the end; its change of folder is lost.
    """
    if apart or _MAY_SKIP_THE_END_RE.search(command):
        return f'( eval {shlex.quote(command)} )\nrae_code=$?\n[ $rae_code -eq 0 ] || echo "Exit code $rae_code"\ntrue'
    return _SAYS_ITS_CODE + command


def piped_command(vault: Path, command: str, *, keep_jobs: bool = False) -> str:
    """Check a POSIX command's output without taking over its shell or changing its exit code."""
    from .shell import shell_command

    pipe = vault.with_name(uuid.uuid4().hex)
    done = pipe.with_suffix(".done")
    os.mkfifo(pipe, 0o600)
    path, ack, folder = (shlex.quote(str(one)) for one in (pipe, done, vault.parent))
    reader = shlex.join([*shell_command(vault), *options_for(command), "--pipe", str(pipe)])
    run = f"eval {shlex.quote(command)}"
    # Bash background groups inherit even the descriptors saved to restore the shell's output.
    # A persistent terminal keeps its folder, its jobs and its end: `exit` ends it, as without rae.
    if not keep_jobs and (ends_session(command) or _background(command)):
        run = f"( {run} )"
    # A subshell owns the reader so a bare wait cannot wait for it. Background writers need not close the pipe.
    # The reader says it is done with a file: nothing blocks it when the command ended the shell.
    return (
        f'rae_status=$?\n( {{ {reader} < {path}; echo $? > {ack}.new; /bin/mv {ack}.new {ack}; }} & )\n'
        f'(exit "$rae_status")\n{run} > {path} 2>&1\nrae_status=$?\n/bin/rm -f {path}\n'
        f"until [ -e {ack} ] || [ ! -d {folder} ]; do /bin/sleep 0.02; done\n"
        f"read -r rae_reader < {ack}\n/bin/rm -f {ack}\n"
        '[ "$rae_reader" = 0 ] && (exit "$rae_status")'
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
        self.vault = Vault.create(scripts_dir / ".env", run_id=scripts_dir.name)
        self.masker = Masker(self.vault)
        self.filler = EnvFiller(self.vault, scripts_dir / ".env")
        try:
            self.vault.refresh()
        except BaseException:
            if self.vault.owner:
                self.vault.owner.close()
            if not remove_folder(folder := self.vault.path.parent):
                print(f"could not be removed, delete it yourself: {folder}", file=sys.stderr)
            raise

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

    def redact(self, text: str) -> str:
        """Check before a tool result is displayed, logged or shortened."""
        from .shell import WITHHELD

        try:
            self.vault.refresh()
            return self.masker.known(text)
        except Exception:
            return WITHHELD

    def shield(self, command: list[str], recording: Path | None, *, own_temporary: bool = False) -> list[str]:
        """The command that starts a browser's MCP server, with rae between it and the agent."""
        options = ["--vault", str(self.vault.path), "--files", str(self.browser_files)]
        if recording is not None:
            options += ["--recording", str(recording), str(self.copy)]
        if own_temporary:
            options += ["--temporary", str(self.browser_files.with_name("browser-temporary"))]
        return [sys.executable, "-P", "-m", "reverse_api.privacy.shield", *options, "--", *command]

    def shell_command(self, command: str, *, persistent: bool = False) -> str:
        """Mask both streams before the SDK sees a failure. A pipeline would run the command in a subshell."""
        if persistent and ends_session(command):
            return ending_well(command, apart=True)
        if sys.platform == "win32":
            return ending_well(command)
        return piped_command(self.vault.path, command, keep_jobs=persistent)

    async def after_tool(self, given: Any, _tool_use_id: str | None, _context: Any) -> Any:
        """With Claude Code, what every tool answers is masked too, a command's output included."""
        name, answer = str(given["tool_name"]), given.get("tool_response")
        if name.startswith("mcp__"):  # the shield did it
            return {}
        self.vault.refresh()
        asked = given.get("tool_input")
        command = asked.get("command") if isinstance(asked, dict) else None
        options = options_for(command if isinstance(command, str) else "", json.dumps(asked, default=str))
        masked = in_every_text(answer, mask_for(self.masker, options))
        if masked == answer:
            return {}
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": masked}}

    def close(self) -> Path | None:
        """Ends the hiding. The folder of the real values, when it could not be removed."""
        try:
            self.filler.stop()
        finally:
            if self.vault.owner:
                self.vault.owner.close()
            gone = remove_folder(self.vault.path.parent)
        return None if gone else self.vault.path.parent
