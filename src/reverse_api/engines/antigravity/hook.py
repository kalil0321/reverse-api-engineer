"""Before a tool runs in the Antigravity SDK or agy. Neither post-tool hook can edit the original output."""

from __future__ import annotations

import json
import shlex
import sys
import tempfile
from pathlib import Path
from typing import Any

from ...privacy.capture import masked_file
from ...privacy.masking import Masker
from ...privacy.printed import mask_for, options_for
from ...privacy.run import piped_command
from ...privacy.vault import Vault

_READ = ("view_file", "read_file", "view_file_outline")
_SEARCH = ("grep_search", "search_directory", "code_search", "view_code_item")
CHECKED = ("run_command", *_READ, *_SEARCH)
_PICTURES = (".png", ".jpg", ".jpeg", ".gif", ".webp")
REFUSED = "rae could not check this tool's output for credentials, so the tool was not run."
if sys.platform != "win32":
    REFUSED += " Use run_command to read or search text."


def changed_args(name: str, args: dict[str, Any], masker: Masker, copies: Path) -> dict[str, str] | None:
    """Only the fields to replace. The harness merges them with the other arguments."""
    vault = masker.vault
    if name == "run_command":
        if sys.platform == "win32":
            return None
        key, = [k for k in ("CommandLine", "command_line", "command", "cmd") if k in args]
        return {key: piped_command(vault.path, args[key], keep_jobs=args.get("RunPersistent") is True)}
    if name in _SEARCH:
        raise ValueError(REFUSED)  # a directory search cannot be redirected to a single checked copy
    if name not in _READ:
        return None
    key, = [k for k in ("AbsolutePath", "Path", "file_path", "path") if k in args]
    if vault.env_file is None:
        raise ValueError(REFUSED)
    scripts = vault.env_file.parent.resolve()
    source = (scripts / args[key]).resolve()
    if not (source.is_relative_to(scripts) or source.is_relative_to(copies.parent.resolve())) or not source.is_file():
        raise ValueError(REFUSED)
    if source.suffix.lower() in _PICTURES:
        return None
    vault.refresh()
    copy = Path(tempfile.mkdtemp(dir=copies)) / source.name
    masked_file(source, copy, masker, mask_for(masker, options_for("", str(source))))
    if not copy.is_file():
        raise ValueError(REFUSED)
    return {key: str(copy)}


def agy_workspace(vault: Path, work: Path) -> Path:
    """An extra workspace for this turn only, leaving the client's own .agents alone."""
    root = Path(tempfile.mkdtemp(dir=work))
    hooks = root / ".agents"
    hooks.mkdir()
    run = shlex.join([sys.executable, "-P", "-m", "reverse_api.engines.antigravity.hook", str(vault), str(root)])
    # agy ignores a hook that exits with an error. Even a failed launch must answer with a decision.
    deny = shlex.quote(json.dumps({"decision": "deny", "reason": REFUSED}))
    command = {"type": "command", "command": f"{run} 2>/dev/null || printf '%s' {deny}", "timeout": 600}
    group = {"matcher": "|".join(CHECKED), "hooks": [command]}
    (hooks / "hooks.json").write_text(json.dumps({"rae": {"PreToolUse": [group]}}), encoding="utf-8")
    return root


def was_asked(root: Path) -> bool:
    """Whether agy ran the hook of this workspace."""
    return (root / "asked").exists()


if __name__ == "__main__":
    Path(sys.argv[2], "asked").touch()
    call = json.load(sys.stdin.buffer)["toolCall"]
    change = changed_args(call["name"], call["args"], Masker(Vault.open(Path(sys.argv[1]))), Path(sys.argv[2]))
    print(json.dumps({"decision": "allow", **({"overwrite": change} if change else {})}))
