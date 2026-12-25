"""What a setting, an address or a folder has to be for a run to start with it.

``config.py`` checks the JSON type of a setting when it is read; the values are checked here, before a browser or a
model starts. Only what the run uses is looked at: a wrong Codex effort does not stop a run on Claude."""

from __future__ import annotations

import math
import os
import re
import sys
import urllib.parse
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .engines import effort

LANGUAGES = ("python", "javascript", "typescript", "go", "java", "csharp", "php", "ruby", "c", "powershell")
CHOICES = {
    "sdk": ("claude", "codex", "copilot", "cursor", "opencode", "hermes", "agy", "antigravity"),
    "output_language": LANGUAGES,
    "manual_browser": ("rae", "mine"),
    **{setting: effort.LEVELS[sdk] for sdk, setting in effort.SETTINGS.items()},
}
_ADDRESSES = {"opencode_base_url": "OPENCODE_BASE_URL", "ollama_base_url": "RAE_OLLAMA_BASE_URL"}
"""With the variable that comes before each."""
_SECONDS = {"opencode_silence_limit": "RAE_OPENCODE_SILENCE_LIMIT", "copilot_silence_limit": "RAE_COPILOT_SILENCE_LIMIT"}
_OF_SDK = {
    "claude": ("claude_effort",),
    "codex": ("codex_effort",),
    "antigravity": ("antigravity_thinking_level",),
    "copilot": ("copilot_silence_limit",),
    "cursor": ("cursor_setting_sources",),
    "hermes": ("hermes_max_turns",),
    "opencode": ("opencode_base_url", "opencode_silence_limit"),
}

_DEVICE_RE = re.compile(r"(?i)(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9¹²³])\s*(?:\..*)?")
_NOT_IN_WINDOWS_RE = re.compile(r'[<>:"|?*\x00-\x1f]')


def tidy(key: str, value: Any) -> Any:
    """The word a setting takes, written as rae writes it: ``Python`` is ``python``."""
    return word if isinstance(value, str) and (word := value.strip().lower()) in CHOICES.get(key, ()) else value


def address_problem(url: str) -> str | None:
    """Why a browser or a request cannot go to an address; None when it can."""
    if any(char.isspace() or ord(char) < 32 for char in url.partition("://")[2].partition("/")[0]) or "\0" in url:
        return "its host holds a space or a control character"
    try:
        parts = urllib.parse.urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return "its host or its port is not one"
    if parts.scheme.lower() not in ("http", "https"):
        return "it must start with http:// or https://"
    return None if host and port != 0 else "it has no host" if not host else "its port is not one"


def folder_problem(folder: str, windows: bool = sys.platform == "win32") -> str | None:
    """Why no folder can be made there; None when one can, or is there."""
    if not folder.strip():
        return "it is empty"
    if any(ord(c) < 32 for c in folder):
        return "it holds a control character: in JSON, write a Windows path with / or with two backslashes"
    if windows:
        for part in re.split(r"[\\/]", re.sub(r"^(?:[\\/]{2}[?.][\\/])?(?:[A-Za-z]:)?", "", folder)):
            if part in ("", ".", ".."):
                continue
            if _NOT_IN_WINDOWS_RE.search(part) or part[-1] in ". " or _DEVICE_RE.fullmatch(part):
                return f"Windows takes no folder named {part!r}"
    try:
        whole = Path(folder).expanduser().absolute()
        there = next(path for path in (whole, *whole.parents) if os.path.lexists(path))
        return None if there.is_dir() else f"{there} is not a folder"
    except (OSError, RuntimeError, StopIteration) as e:  # no home for ~, or a drive that is not there
        return str(e) or "its drive is not there"


def setting_problem(key: str, value: Any) -> str | None:
    """What is wrong with the value of a setting; None when a run can use it."""
    if value is None:
        return None
    if key in CHOICES:
        return None if value in CHOICES[key] else f"must be one of {', '.join(CHOICES[key])}"
    if key in _ADDRESSES:
        problem = address_problem(value) if isinstance(value, str) else "it is not a text"
        return f"must be an address such as http://127.0.0.1:4096: {problem}" if value and problem else None
    if key in _SECONDS:
        return None if _seconds(value) else "must be a number of seconds above 0"
    if key == "hermes_max_turns":
        return None if value >= 0 else "must be 0 or more"
    if key == "cursor_setting_sources":
        return None if all(isinstance(one, str) for one in value) else "must list words only"
    if key == "output_dir":
        return f"cannot be used: {problem}" if value and (problem := folder_problem(value)) else None
    return None


def _seconds(value: Any) -> bool:
    try:
        return 0 < float(value) < math.inf
    except (TypeError, ValueError, OverflowError):
        return False


def _given(config: Any, sdk: str, *, writes: bool) -> Iterator[tuple[str, str, Any]]:
    """The values a run on ``sdk`` starts with: the setting, what the user knows it by, and its value."""
    keys = ("sdk", *(("output_language",) if writes else ()), *_OF_SDK.get(sdk, ()))
    if sdk == "opencode" and config.get("opencode_provider") == "ollama":
        keys += ("ollama_base_url",)
    for key in keys:
        variable = {**_ADDRESSES, **_SECONDS}.get(key)
        if variable and (text := os.environ.get(variable, "").strip()):
            yield key, variable, f"http://{text}" if key == "ollama_base_url" and "://" not in text else text
        else:
            yield key, key, sdk if key == "sdk" else config.get(key)


def refusal(
    config: Any, sdk: str, *, url: str | None = None, output_dir: str | None = None, writes: bool = True
) -> dict[str, Any] | None:
    """The error of a run whose settings or options cannot work, None when it may start. ``writes`` when it writes a new
    client, in the language of the settings."""
    if url and (problem := address_problem(url)):
        return {"error": f"url cannot be opened: {problem}", "error_kind": "misuse", "error_reported": True}
    if output_dir and (problem := setting_problem("output_dir", output_dir)):
        return {"error": f"output_dir {output_dir!r} {problem}", "error_kind": "misuse", "error_reported": True}
    for key, name, value in _given(config, sdk, writes=writes):
        if problem := setting_problem(key, value):
            where = "" if name != key else "; fix it in /settings or in config.json"
            return {"error": f"{name} {value!r} {problem}{where}", "error_kind": "config_invalid", "error_reported": True}
    return None
