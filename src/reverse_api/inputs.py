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
from itertools import chain
from pathlib import Path
from typing import Any

from .engines import effort

LANGUAGES = ("python", "javascript", "typescript", "go", "java", "csharp", "php", "ruby", "c", "powershell")
CHOICES = {
    "sdk": ("claude", "codex", "copilot", "cursor", "opencode", "hermes", "agy", "antigravity"),
    "output_language": LANGUAGES,
    "agent_provider": ("auto", "chrome-mcp", "agent-browser"),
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
    if any(char.isspace() or ord(char) < 32 for char in re.split(r"[/?#]", url.partition("://")[2])[0]) or "\0" in url:
        return "its host holds a space or a control character"
    try:
        parts = urllib.parse.urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return "check the host name and port number"
    if parts.scheme.lower() not in ("http", "https"):
        return "it must start with http:// or https://"
    if not host or host.startswith("--"):  # https://--json, from an option that was given no value
        return "it has no host"
    return "its port is not one" if port == 0 else None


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
        return None if value > 0 else "must be 1 or more, or null for the cap of your Hermes settings"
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


def _given(config: Any, sdk: str, model: str | None, resume: dict[str, Any] | None) -> Iterator[tuple[str, str, Any]]:
    """The values a run on ``sdk`` starts with: the setting, what the user knows it by, and its value."""
    from .engines.opencode.urls import is_local_url

    keys = _OF_SDK.get(sdk, ())
    before = (resume or {}).get("sdk_session") or {}
    if sdk == "claude":
        chosen = model or before.get("model") or config.get("claude_code_model") or ""
        if not effort.levels_of(sdk, chosen):
            keys = ()
    if sdk == "opencode":
        chosen = model or config.get("opencode_model") or ""
        named = chosen.partition("/")[0] if "/" in chosen else None
        if (before.get("provider") or named or config.get("opencode_provider")) == "ollama":
            keys += ("ollama_base_url",)
    yield "sdk", "sdk", sdk
    values: dict[str, Any] = {}
    for key in keys:
        if key == "ollama_base_url" and (server := values["opencode_base_url"]) and not is_local_url(server):
            continue  # a server elsewhere reaches an Ollama of its own
        variable, name, values[key] = {**_ADDRESSES, **_SECONDS}.get(key), key, config.get(key)
        if variable and (text := os.environ.get(variable, "").strip()):
            name, values[key] = variable, f"http://{text}" if key == "ollama_base_url" and "://" not in text else text
        yield key, name, values[key]


def _refused(message: str, kind: str) -> dict[str, Any]:
    return {"error": message, "error_kind": kind, "error_reported": True}


def language_refusal(language: Any) -> dict[str, Any] | None:
    """The error of a run that would write its client in a language rae does not know."""
    problem = setting_problem("output_language", language)
    return _refused(f"output_language {language!r} {problem}; fix it in /settings or in config.json", "config_invalid") if problem else None


def refusal(
    config: Any,
    sdk: str | None,
    *,
    url: str | None = None,
    output_dir: str | None = None,
    language: Any = None,
    browser: str | None = None,
    model: str | None = None,
    resume: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The error of a run whose settings or options cannot work, None when it may start. ``language`` when it writes a
    new client, ``browser`` when an agent drives one, ``resume`` for the past run it reopens. No ``sdk`` when no model runs."""
    if url and (problem := address_problem(url)):
        return _refused(f"url cannot be opened: {problem}", "misuse")
    folder = output_dir or config.get("output_dir")
    if folder and (problem := setting_problem("output_dir", folder)):
        return _refused(f"output_dir {folder!r} {problem}", "misuse" if output_dir else "config_invalid")
    if refused := language_refusal(language):
        return refused
    given = _given(config, sdk, model, resume) if sdk is not None else ()
    for key, name, value in chain([("agent_provider", "agent_provider", browser)], given):
        if problem := setting_problem(key, value):
            said = name if key in _ADDRESSES else f"{name} {value!r}"  # an address may hold a password
            where = "" if name != key else "; fix it in /settings or in config.json"
            return _refused(f"{said} {problem}{where}", "config_invalid")
    return None
