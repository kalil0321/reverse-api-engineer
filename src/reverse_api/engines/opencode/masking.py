"""Hides the credentials in what OpenCode's own tools answer: a plugin of the server rae starts asks rae before the
model, or OpenCode's own records, get an answer.

rae answers for the run in progress only. With no run, or no rae, the plugin withholds the answer.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import socketserver
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx2 as httpx

from ..hiding import masked_answer
from .client import opencode_data, opencode_request
from .settings import OpenCodeSetupError

if TYPE_CHECKING:
    from ...privacy.run import RunPrivacy

_PLUGIN = Path(__file__).with_name("masking_plugin")
_PLUGIN_ID = "rae.masking"
_KEPT_RE = re.compile(r"sh_[0-9A-Za-z]{20,}\.out")
_LOAD_WAIT = 120.0
_LATE = 5.0
_LARGEST = 20_000_000


class _Question(socketserver.StreamRequestHandler):
    server: _Answers

    def handle(self) -> None:
        asked = json.loads(self.rfile.readline())
        run = self.server.run
        if run is None or not secrets.compare_digest(str(asked.get("key")), self.server.key):
            return  # no answer: withheld
        if asked.get("kept"):
            self.server.keep(run, Path(asked["kept"]), asked.get("identity"))
            self.wfile.write(b'{"answer":true}')
            return
        shown = asyncio.run(masked_answer(run, "opencode", asked.get("input"), asked.get("answer")))
        self.wfile.write(json.dumps({"answer": shown}).encode())


@dataclass
class _Kept:
    path: Path
    run: RunPrivacy
    original: os.stat_result | None
    prefix: bytes


class _Answers(socketserver.ThreadingTCPServer):
    """One for the process, as the server rae starts: its port and key are in that server's settings."""

    daemon_threads = True
    run: RunPrivacy | None = None
    kept: list[_Kept]
    """The files OpenCode keeps what the run's commands printed in."""
    left: list[_Kept]
    """Those of the runs before that could not be masked, each with what knows its values."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Question)
        self.kept, self.left = [], []
        self.key = secrets.token_hex(16)
        threading.Thread(target=self.serve_forever, name="rae-opencode-masking", daemon=True).start()

    def keep(self, run: RunPrivacy, path: Path, identity: Any) -> None:
        if not _KEPT_RE.fullmatch(path.name):
            return
        original, prefix = None, b""
        try:
            info = path.lstat()
            # On Windows, Node gives the low 32 bits of the volume's id, and Python from 3.12 on gives all 64.
            devices = {info.st_dev, info.st_dev & 0xFFFFFFFF} if os.name == "nt" else {info.st_dev}
            if _allowed(path, info) and identity in [[str(device), str(info.st_ino)] for device in devices]:
                with path.open("rb") as file:
                    if os.path.samestat(info, os.fstat(file.fileno())):
                        prefix = hashlib.sha256(file.read(info.st_size)).digest()
                        original = info
        except OSError:
            pass
        self.kept.append(_Kept(path, run, original, prefix))

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Nothing was answered, so the plugin withholds: a traceback here could show what was asked."""


_answers: _Answers | None = None


def _allowed(path: Path, info: os.stat_result) -> bool:
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    root = data / "opencode" / "shell"
    return (
        path.is_absolute() and path.parent.parent == root and not root.is_symlink()
        and re.fullmatch("[0-9a-f]{40}", path.parent.name) is not None and path.parent.resolve() == root.resolve() / path.parent.name
        and stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_ino != 0 and info.st_size <= _LARGEST
    )


def _mask_kept(kept: _Kept) -> bool | None:
    """Write through the checked handle. Only a file still in use (None) is worth trying again."""
    path, run, original = kept.path, kept.run, kept.original
    if original is None:
        return False
    try:
        current = path.lstat()
        if not _allowed(path, current) or not os.path.samestat(original, current):
            return False
        if getattr(original, "st_birthtime", None) != getattr(current, "st_birthtime", None):
            return False
        with path.open("r+b") as file:
            if not os.path.samestat(original, os.fstat(file.fileno())):
                return False
            raw = file.read(_LARGEST + 1)
            # A command can append to its file after the plugin names it.
            if len(raw) > _LARGEST or hashlib.sha256(raw[: original.st_size]).digest() != kept.prefix:
                return False
            run.vault.refresh()
            text = raw.decode("utf-8", "surrogateescape")
            masked = run.masker.known(text)
            latest = path.lstat()
            if not os.path.samestat(current, latest) or current.st_ctime_ns != latest.st_ctime_ns or latest.st_size != len(raw):
                return False
            if masked != text:
                file.seek(0)
                file.write(masked.encode("utf-8", "surrogateescape"))
                file.truncate()
        return True
    except PermissionError:
        return None
    except Exception:
        return False


def answer_for(run: RunPrivacy | None) -> list[Path]:
    """The run whose credentials are hidden from now on; None when it ends. Gives the files that still hold some:
    they are tried again when the next run starts or ends."""
    global _answers
    if _answers is None:
        if run is None:
            return []
        _answers = _Answers()
    answers = _answers
    answers.run = run
    kept, answers.kept = answers.kept, []
    answers.left.extend(kept)
    unchecked = []

    def masked() -> bool:
        pending, answers.left = answers.left, []
        for item in pending:
            result = _mask_kept(item)
            if result is None:
                answers.left.append(item)
            elif not result:
                unchecked.append(item.path)
        return not answers.left

    from ...privacy.run import done_in_time

    done_in_time(masked)
    return unchecked + [item.path for item in answers.left]


def masking_env(env: dict[str, str]) -> dict[str, str]:
    """The environment of a server rae starts, with the plugin added to the settings it holds, or to the user's."""
    assert _answers is not None
    raw = env.get("OPENCODE_CONFIG_CONTENT") or os.environ.get("OPENCODE_CONFIG_CONTENT", "").strip() or "{}"
    try:
        config = json.loads(raw)
        plugins = [*config.get("plugins", []), {"package": str(_PLUGIN), "options": {"port": _answers.server_address[1], "key": _answers.key}}]
    except (ValueError, AttributeError, TypeError) as error:
        raise OpenCodeSetupError(f"OPENCODE_CONFIG_CONTENT cannot be read, so rae cannot add to it: {error}") from error
    return {**env, "OPENCODE_CONFIG_CONTENT": json.dumps({**config, "plugins": plugins}, separators=(",", ":"), sort_keys=True)}


async def check_masking(client: httpx.AsyncClient, location: dict[str, str]) -> None:
    """Refuses a server that did not load the plugin: its commands would show the model the credentials.

    A server lists no plugin at all until it has loaded them, its own included."""
    deadline, loaded = time.monotonic() + _LOAD_WAIT, False
    while True:
        plugins = opencode_data(await opencode_request(client, "GET", "/api/plugin", params=location))
        states = [plugin.get("state") or {} for plugin in plugins if _is_ours(plugin)]
        if any(state.get("status") == "active" for state in states):
            return
        if plugins and not loaded:
            deadline, loaded = min(deadline, time.monotonic() + _LATE), True
        failure = next((state["error"] for state in states if state.get("error")), None)
        if failure or time.monotonic() >= deadline:
            why = failure or ("your settings may refuse plugins" if loaded else f"it was still loading its plugins after {_LOAD_WAIT:.0f} s")
            raise OpenCodeSetupError(
                f"OpenCode did not load what hides the credentials from the model ({why}). --show-credentials runs without hiding them."
            )
        await asyncio.sleep(0.25)


def _is_ours(plugin: dict[str, Any]) -> bool:
    """One that failed to load is listed by its path alone."""
    return plugin.get("id") == _PLUGIN_ID or (plugin.get("source") or {}).get("path") == str(_PLUGIN)
