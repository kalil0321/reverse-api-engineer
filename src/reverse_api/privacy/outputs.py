"""The files the browser's server writes for the agent: which ones a call wrote, and masking those, and no other."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

from .capture import mask_in_place
from .masking import Masker

# The endings chrome-devtools-mcp gives a file, whatever the agent asked, for each argument that names one to write.
_CHOSEN: dict[tuple[str, str], Callable[[dict[str, Any]], str]] = {
    ("take_snapshot", "filePath"): lambda _: ".txt",
    ("take_screenshot", "filePath"): lambda given: {"jpeg": ".jpeg", "webp": ".webp"}.get(str(given.get("format")), ".png"),
    ("evaluate_script", "filePath"): lambda _: ".json",
    ("get_network_request", "requestFilePath"): lambda _: ".network-request",
    ("get_network_request", "responseFilePath"): lambda _: ".network-response",
    ("take_heapsnapshot", "filePath"): lambda _: ".heapsnapshot",
    ("performance_start_trace", "filePath"): lambda given: ".gz" if str(given["filePath"]).endswith(".gz") else ".json",
    ("performance_stop_trace", "filePath"): lambda given: ".gz" if str(given["filePath"]).endswith(".gz") else ".json",
}
# Playwright writes the name as it is given.
_NAMED = frozenset(
    f"browser_{name}"
    for name in ("snapshot", "take_screenshot", "console_messages", "evaluate", "find", "network_request", "network_requests")
)
_REPORTS = ("report.html", "report.json")
# Without a path, chrome-devtools-mcp puts a report or a large screenshot in a new folder of its temporary one.
_UNASKED = "chrome-devtools-mcp-*/*"

Stamp = tuple[int, int, int] | None


class NotMasked(Exception):
    """A file the agent hears of still holds what the site wrote."""


def _stamp(path: Path) -> Stamp:
    try:
        stat = path.stat()
        return stat.st_ino, stat.st_mtime_ns, stat.st_size
    except (OSError, ValueError):
        return None


def _texts(result: Any) -> list[str]:
    blocks = result.get("content") if isinstance(result, dict) else None
    return [block["text"] for block in blocks or () if isinstance(block, dict) and isinstance(block.get("text"), str)]


def _names(said: str, path: Path) -> bool:
    """Whether an answer gives a file as written: by its whole path, or in Playwright's link to it."""
    text = said.lower().replace("\\", "/")
    return any(whole.lower().replace("\\", "/") in text for whole in (str(path), os.path.realpath(path))) or f"/{path.name.lower()})" in text


@dataclass(frozen=True)
class Output:
    """A file a call may write, as it was when the call started."""

    path: Path
    named: bool
    """Whether the agent gave this very name, and not one the server made it from."""
    before: Stamp


class Outputs:
    def __init__(self, masker: Masker, own: Path | None, temporary: Path | None = None) -> None:
        """``own`` is the server's folder, and ``temporary`` its temporary one, which holds its browser's profile too."""
        self.masker, self.own, self.temporary = masker, own, temporary
        self._workspace = Path.cwd()
        self._seen: dict[Path, Stamp] = {}

    def workspace(self, roots: Any) -> None:
        """The agent's own folder, where Playwright puts a file given without one."""
        for root in roots:
            address = urlsplit(root["uri"]) if isinstance(root, dict) and isinstance(root.get("uri"), str) else None
            if address and address.scheme == "file":
                share = f"//{address.netloc}" if address.netloc.lower() not in ("", "localhost") else ""
                self._workspace = Path(share + url2pathname(address.path))
                return

    def before(self, call: dict[str, Any]) -> list[Output]:
        """The files the call may write."""
        tool, given = str(call.get("name")), call.get("arguments")
        given = given if isinstance(given, dict) else {}
        outputs = []
        for key, value in given.items():
            if not isinstance(value, str) or not value:
                continue
            asked = Path.cwd() / value
            if (tool, key) == ("lighthouse_audit", "outputDirPath"):
                outputs += [Output(asked / name, False, _stamp(asked / name)) for name in _REPORTS]
            elif tool in _NAMED and key == "filename":
                outputs.append(Output(self._workspace / value, True, _stamp(self._workspace / value)))
            elif (ending := _CHOSEN.get((tool, key))) and asked.name:
                path = asked.with_suffix(ending(given))
                outputs.append(Output(path, path == asked, _stamp(path)))
        return outputs

    def mask(self, outputs: list[Output], result: Any, stored: Callable[[str], str] | None = None) -> list[str]:
        """Masks what a call wrote, and gives the names of the files it left as they are. ``NotMasked`` when the agent
        is told of one as written, and it could not be masked. ``result`` is None for a call that failed."""
        said = "\n".join(_texts(result)) if result is not None and not result.get("isError") else None
        written, left, failed = [], [], []
        for output in outputs:
            if self.own and output.path.is_relative_to(self.own):
                continue
            changed = _stamp(output.path) not in (None, output.before)
            if said is None or not _names(said, output.path):
                left += [str(output.path)] if changed else []  # another program may have written it
            elif changed and self._may_rewrite(output):
                written.append(output.path)
            else:
                failed.append(str(output.path))
        for path in dict.fromkeys([*written, *self._servers_own()]):
            stamp = _stamp(path)
            if stamp is None or self._seen.get(path, ()) == stamp:
                continue
            told = path in written or path.name in (said or "")
            try:
                if not mask_in_place(path, self.masker, stored if told else None) and told:
                    (failed if stored else left).append(str(path))
                self._seen[path] = _stamp(path)
            except FileNotFoundError:
                continue
            except (OSError, ValueError, MemoryError):
                if told:
                    failed.append(str(path))
        if failed:
            raise NotMasked(", ".join(failed))
        return left

    def _may_rewrite(self, output: Output) -> bool:
        """A file that was there before is the server's when the agent gave its very name, or when rae masked it last."""
        return output.before is None or output.named or self._seen.get(output.path, ()) == output.before

    def _servers_own(self) -> list[Path]:
        own = self.own.rglob("*") if self.own and self.own.is_dir() else ()
        unasked = self.temporary.glob(_UNASKED) if self.temporary and self.temporary.is_dir() else ()
        return [path for path in (*own, *unasked) if path.is_file()]
