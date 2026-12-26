"""What a click in the session opens, and with what: a page in the browser, a folder or a file in the user's editor."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

from markdown_it.token import Token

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
# No //host: looking at one asks that machine.
_FULL_PATH_RE = re.compile(r"~?/(?!/)|[A-Za-z]:[\\/]")


def file_path(target: str) -> str:
    """A file:// link as a local path: url2pathname turns /C:/x into C:\\x on Windows, and a host makes a UNC path."""
    parsed = urlparse(target)
    path = url2pathname(parsed.path)
    if parsed.netloc and parsed.netloc != "localhost":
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


def open_target(target: str, editor: str | None = None) -> None:
    """Opens a clicked link. Without an ``editor`` that is there, the system opens a file it shows, else its folder."""
    if "://" in target and not target.startswith("file://"):
        _system(target)
        return
    path = Path(file_path(target) if target.startswith("file://") else target)
    if editor in installed_editors():
        _in_editor(path, editor)
        return
    shown = _SHOWN if sys.platform == "win32" else _SHOWN | _SOURCES
    plain_folder = path.is_dir() and not path.suffix  # a folder such as X.app is a program
    _system(str(path if plain_folder or path.suffix.lower() in shown else path.parent))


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
        return path.as_uri() if path.is_absolute() and path.parent != path and path.exists() else None
    except (OSError, RuntimeError, ValueError):
        return None
