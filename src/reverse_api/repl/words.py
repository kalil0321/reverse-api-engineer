"""What a session reads in a line of text or in a past run: a link, a host, the user's own words, a duration."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import PureWindowsPath
from typing import Any
from urllib.parse import urlparse
from urllib.request import url2pathname

from ..runs.clients import SCRIPT_EXTENSIONS
from .describe import first_line

URL_IN_PROMPT = re.compile(r"https?://([^/\s]+)|\b((?:[\w-]+\.)+(?:com|io|co|ch|de|fr|uk|org|net|dev|ai|app|so|sh|eu|jobs))\b")


def file_path(target: str) -> str:
    """A file:// link as a local path: url2pathname turns /C:/x into C:\\x on Windows, and a host makes a UNC path."""
    parsed = urlparse(target)
    path = url2pathname(parsed.path)
    if parsed.netloc and parsed.netloc != "localhost":
        sep = "\\" if sys.platform == "win32" else "/"
        path = f"{sep}{sep}{parsed.netloc}{path}"
    return path


def open_target(target: str) -> None:
    """Open a clicked link: files with the system's default app, URLs in the browser."""
    path = file_path(target) if target.startswith("file://") else target
    if sys.platform == "win32":
        # Windows runs a program it is asked to open: its folder is opened instead.
        if "://" not in path and PureWindowsPath(path).suffix.lower() in SCRIPT_EXTENSIONS:
            path = str(PureWindowsPath(path).parent)
        os.startfile(path)  # type: ignore[attr-defined]  # noqa: S606
        return
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    subprocess.Popen([opener, path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # noqa: S603


def host_in(prompt: str) -> str:
    m = URL_IN_PROMPT.search(prompt)
    return (m.group(1) or m.group(2) or "") if m else ""


def user_words(prompt: Any) -> str:
    """What the user asked: the mission inside an agent's brief, the instructions or prompt inside an engineer's,
    else the message itself."""
    text = str(prompt or "")
    found = (
        re.search(r"<mission>(.*?)</mission>", text, re.DOTALL)
        or re.search(r"\nAdditional instructions:\n(.*?)(?:\n## |\Z)", text, re.DOTALL)
        or re.search(r"<user_prompt>(.*?)</user_prompt>", text, re.DOTALL)
    )
    words = (found.group(1) if found else text).strip()
    return words if len(words) <= 500 else first_line(words, 200)


RUN_PAUSE = 600  # seconds between two messages past which the run was waiting or set aside, not working


def run_durations(messages: list[dict[str, Any]]) -> list[float]:
    """Seconds a run had worked by each of its saved messages, without the long pauses of a resumed run."""
    total, last, worked = 0.0, None, []
    for msg in messages:
        try:
            stamp: datetime | None = datetime.fromisoformat(str(msg.get("timestamp")))
        except ValueError:
            stamp = None
        if stamp is not None and last is not None and 0 <= (gap := (stamp - last).total_seconds()) <= RUN_PAUSE:
            total += gap
        last = stamp or last
        worked.append(total)
    return worked


def run_duration(messages: list[dict[str, Any]]) -> float:
    worked = run_durations(messages)
    return worked[-1] if worked else 0.0
