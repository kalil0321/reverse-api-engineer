"""Stand-ins that would reach a client at run time."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .env_lines import is_misread, readable, statements
from .vault import MISREAD, NOT_KEPT, STAND_IN, Vault

_LEFT_RE = re.compile(f"{STAND_IN}|{re.escape(NOT_KEPT)}")


def _code(path: Path, text: str) -> str:
    from pygments.lexers import get_lexer_for_filename
    from pygments.token import Comment
    from pygments.util import ClassNotFound

    try:
        lexer = get_lexer_for_filename(path.name)
    except ClassNotFound:
        return text
    return "".join(value if kind not in Comment or kind in Comment.Preproc else " " for kind, value in lexer.get_tokens(text))


def remaining(env: Path, vault: Vault) -> list[tuple[Path, str]]:
    from ..checks.secrets import _is_dotenv_style, _iter_scannable_files, _parse_dotenv_line, _read_bounded, _read_text, _Unscannable

    found: dict[tuple[Path, str], None] = {}
    for path in [env, *_iter_scannable_files(env.parent)]:
        try:
            text = readable(_read_bounded(str(path))) if path == env else _read_text(path)
        except _Unscannable:
            continue
        if _is_dotenv_style(path.name):
            if path.name.lower().endswith((".example", ".sample", ".template")):
                continue
            values = [pair[1] for line in statements(text) if (pair := _parse_dotenv_line(line))]
            if path == env and any(is_misread(value) and vault.in_part(value) for value in values):
                found[path, MISREAD] = None
            text = "\n".join(values)
        elif path.suffix.lower() in {".md", ".mdx", ".rst"} or not _LEFT_RE.search(text):
            continue
        else:
            text = _code(path, text)
        found.update({(path, m[0]): None for m in _LEFT_RE.finditer(text)})
    return list(found)


def stand_in_error(warnings: list[dict[str, Any]]) -> str | None:
    for warning in warnings:
        if isinstance(warning, dict) and warning.get("code") == "stand_ins_left":
            return str(warning.get("message") or "the client still contains stand-ins for credentials")
    return None
