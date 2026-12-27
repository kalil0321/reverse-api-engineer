"""Codex's hook before each command: puts rae between the command and what Codex reads of it.

    python -I -S hook.py WHAT GOES BEFORE A SHELL...

It runs alone, outside the package, to start fast. Codex runs a command as it is when a hook fails, unless the hook
ends with 2: whatever goes wrong here has to end that way (see ``hook_command``).
"""

from __future__ import annotations

import json
import runpy
import shlex
import sys
from pathlib import Path
from typing import Any

_REFUSED = "rae could not hide the credentials this command may show, so it was not run"


def hook_command(before: list[str], python: str = sys.executable) -> str:
    """The hook, as Codex's shell runs it."""
    return f"{shlex.join([python, '-I', '-S', __file__, *before])} || {{ echo {shlex.quote(_REFUSED)} >&2; exit 2; }}"


def answer(asked: dict[str, Any], before: list[str]) -> dict[str, Any]:
    """The same call, with its command wrapped."""
    wrapped = runpy.run_path(str(Path(__file__).parents[2] / "privacy" / "shell.py"))["wrapped"]
    given = asked["tool_input"]
    changed = {**given, "command": wrapped(given["command"], before)}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow", "updatedInput": changed}}


if __name__ == "__main__":
    print(json.dumps(answer(json.load(sys.stdin), sys.argv[1:])))
