"""Hides credentials in what Codex's own commands print: its hook wraps each command, and rae checks that it did."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ...privacy.shell import shell_command
from .hook import hook_command

_SECONDS = 600
"""Codex runs a command as it is once its hook takes longer."""


class CannotMask(RuntimeError):
    """Codex would run commands whose output nothing masks."""


def _hook(vault: Path) -> dict[str, Any]:
    return {"type": "command", "command": hook_command(shell_command(vault)), "timeout": _SECONDS}


def launch_overrides(vault: Path) -> tuple[str, ...]:
    """The hook as Codex's launch settings, for it to list. It runs from ``thread_config``, once trusted."""
    fields = ",".join(f"{name}={json.dumps(value)}" for name, value in _hook(vault).items())
    return (f'hooks.PreToolUse=[{{matcher="Bash",hooks=[{{{fields}}}]}}]',)


async def thread_config(codex: Any, vault: Path, folder: Path) -> dict[str, Any]:
    """The hook as a thread's settings, trusted alone: Codex skips one it was not told to trust, by a hash it makes itself."""
    from openai_codex.generated.v2_all import HooksListResponse

    hook = _hook(vault)
    listed = await codex._client.request("hooks/list", {"cwds": [str(folder)]}, response_model=HooksListResponse)
    found = [getattr(one, "root", one) for entry in listed.data for one in entry.hooks]
    trusted = {one.key: {"trusted_hash": one.current_hash} for one in found if getattr(one, "command", None) == hook["command"]}
    if not trusted:
        raise CannotMask("Codex did not take the hook that hides credentials in what its commands print. --show-credentials runs without it")
    return {"PreToolUse": [{"matcher": "Bash", "hooks": [hook]}], "state": trusted}
