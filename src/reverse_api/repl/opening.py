"""What a click in the session opens, and with what: a page in the browser, a folder or a file in the user's editor."""

from __future__ import annotations

import ntpath
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

from markdown_it import MarkdownIt
from markdown_it.token import Token
from rich.markdown import Markdown

from .text import terminal_safe

# Setting, the application's name on macOS, its command elsewhere. Its links start with the setting: cursor://file/...
EDITORS = {
    "cursor": ("Cursor", "cursor"),
    "vscode": ("Visual Studio Code", "code"),
    "windsurf": ("Windsurf", "windsurf"),
    "zed": ("Zed", "zed"),
}
# Files the system shows. It would run some others: a .js or a .ps1 on Windows, a .command on macOS.
_SHOWN = {".md", ".txt", ".json", ".jsonl", ".csv", ".log", ".toml", ".yaml", ".yml", ".html", ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".svg"}
_SOURCES = {".py", ".js", ".mjs", ".ts", ".go", ".java", ".cs", ".php", ".rb", ".c", ".h"}
# Folders macOS opens as a program or a package.
_BUNDLES = {f".{kind}" for kind in "app action appex bundle framework kext mpkg pkg plugin prefpane saver scptd workflow xpc".split()}
_FULL_PATH_RE = re.compile(r"~[/\\]|/(?![/\\])|[A-Za-z]:[/\\]")


def file_path(target: str) -> str:
    """A file:// link as a local path: url2pathname turns /C:/x into C:\\x on Windows, and a host makes a UNC path."""
    parsed = urlparse(target)
    path = url2pathname(parsed.path)
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        sep = "\\" if sys.platform == "win32" else "/"
        path = f"{sep}{sep}{parsed.netloc}{path}"
    return path


def installed_editors() -> list[str]:
    return [name for name, (app, command) in EDITORS.items() if _installed(app, command)]


def _installed(app: str, command: str) -> bool:
    if sys.platform == "darwin":
        return any((folder / f"{app}.app").is_dir() for folder in (Path("/Applications"), Path.home() / "Applications"))
    else:
        return shutil.which(command) is not None


def open_target(target: str, editor: str | None = None, folders: Sequence[Path] = ()) -> bool:
    """Opens a clicked link: a web page, or a file or folder of this machine. An answer can hold any other link,
    which is left alone. Without an ``editor`` that is there, the system opens a file it shows, else shows where it is.
    A link such as README.md is looked for in ``folders``."""
    try:
        if target.lower().startswith(("http://", "https://")):
            _system(target)
            return True
        path = Path(file_path(target) if target.lower().startswith("file:") else target)
        if not path.is_absolute():
            path = next((there for folder in folders if (there := folder / unquote(target)).exists()), path)
        if not path.is_absolute() or on_another_machine(str(path)) or not path.exists():
            return False
        real = path.resolve()  # what a link leads to is what opens
        if on_another_machine(str(real)):
            return False
        if editor in installed_editors() and not (sys.platform == "win32" and real.drive.startswith("\\\\")):
            _in_editor(real, editor)
        else:
            _show(real)
        return True
    except (OSError, ValueError):  # no opener on this machine, or no app for the file
        return False


def on_another_machine(path: str) -> bool:
    """A Windows network path, except on the share that holds the user's own folders. Looking at one signs in to its machine."""
    if sys.platform == "win32":
        drive = ntpath.splitdrive(path)[0].replace("/", "\\").lower()
        own = {ntpath.splitdrive(str(folder))[0].lower() for folder in (Path.home(), Path.cwd())}
        return drive.startswith("\\\\") and drive not in own
    else:
        return False


def _show(path: Path) -> None:
    mac, windows, kind = sys.platform == "darwin", sys.platform == "win32", path.suffix.lower()
    if path.is_dir():
        if mac and (kind in _BUNDLES or (path / "Contents").is_dir()):
            _start(["open", "-R", str(path)])
        else:
            _folder(path)
    elif kind in _SHOWN if mac or windows else kind in _SHOWN | _SOURCES and not os.access(path, os.X_OK):
        _system(str(path))
    elif mac:
        _start(["open", "-t" if kind in _SOURCES else "-R", str(path)])  # as text, or shown in the Finder
    else:
        _folder(path.parent)


def _folder(path: Path) -> None:
    # Without its last backslash, Windows can run an X.exe beside a folder X.
    _system(str(path).rstrip("\\") + "\\" if sys.platform == "win32" else str(path))


def _in_editor(path: Path, editor: str) -> None:
    app, command = EDITORS[editor]
    if sys.platform == "win32":
        _system(path.as_uri().replace("file:///", f"{editor}://file/", 1))  # its command is a batch file, which reads & and % in a path
    elif sys.platform == "darwin":
        _start(["open", "-a", app, str(path)])
    else:
        _start([shutil.which(command) or command, str(path)])


def _system(target: str) -> None:
    if sys.platform == "win32":
        os.startfile(target)  # type: ignore[attr-defined]  # noqa: S606
        return
    _start(["open" if sys.platform == "darwin" else "xdg-open", target])


def _start(command: list[str]) -> None:
    subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # noqa: S603


class AgentMarkdown(Markdown):
    """Markdown without HTML, so placeholders like /lst/<make>/<model> stay visible. With ``links``, the paths it names
    open with a click; drawn again on every frame, a message still arriving does without, as each looks at the disk."""

    def __init__(self, markup: str, links: bool = True, **kwargs: Any) -> None:
        super().__init__("", **kwargs)
        parser = MarkdownIt().enable("strikethrough").enable("table").disable(["html_inline", "html_block"])
        parsed = parser.parse(markup)
        self.parsed = link_paths(parsed) if links else parsed
        for token in self.parsed:  # after the links, which keep a file's own name
            for part in (token, *(token.children or ())):
                part.content = terminal_safe(part.content)


def link_paths(tokens: list[Token]) -> list[Token]:
    """The agent's words as parsed Markdown, with a link on each full path in `code` that exists."""
    for token in tokens:
        inside, linked = 0, []
        for child in token.children or []:
            inside += child.nesting if child.type in ("link_open", "link_close") else 0
            target = _existing(child.content) if child.type == "code_inline" and not inside else None
            if target:
                linked += [Token("link_open", "a", 1, attrs={"href": target}), child, Token("link_close", "a", -1)]
            else:
                linked.append(child)
        if token.children:
            token.children = linked
    return tokens


def _existing(words: str) -> str | None:
    """The link to a full path that is there: `/Users/me/client/`, `~/client` or `C:\\client`."""
    if not _FULL_PATH_RE.match(words):
        return None
    try:
        path = Path(words).expanduser()
        if on_another_machine(str(path)):
            return None
        return path.as_uri() if path.is_absolute() and path.parent != path and path.exists() else None
    except (OSError, RuntimeError, ValueError):
        return None
