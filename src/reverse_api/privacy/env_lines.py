"""Writes values in a ``.env`` so that python-dotenv, node and rae read them back as they are."""

from __future__ import annotations

import codecs
import locale
import os
import re
import subprocess
import sys
import uuid
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .vault import Vault

_NAME = r"""(?P<quoted>['"]?)(?P<key>[A-Za-z_][\w.-]{0,255})(?P=quoted)"""
_ASSIGN = rf"\s{{0,64}}(?:export\s{{1,16}})?{_NAME}\s{{0,16}}="
ASSIGN_RE = re.compile(_ASSIGN)
SINGLE = r"(?:[^'\\]|\\[\s\S]){0,65536}"
_LINE_RE = re.compile(
    rf"(?P<lead>{_ASSIGN}[ \t]{{0,64}})"
    rf"""(?:"(?P<double>(?:[^"\\]|\\[\s\S]){{0,65536}})"|'(?P<single>{SINGLE})'|"""
    r"""(?P<bare>(?!["']).{0,65536}?))(?P<rest>\s{0,64}(?(bare)(?:(?<=\s)\#.*)?|(?:\#.*)?))"""
)
_ESCAPED_RE = re.compile(r"""\\([\\'"abfnrtv])""")
_LETTERS = {"a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}
LINE_END_RE = re.compile(r"\r\n|\n|\r")
# A quoted value may go on over several lines; anything else ends with its line.
_STATEMENT_RE = re.compile(
    rf"""[ \t]{{0,64}}(?:export[ \t]{{1,16}})?{_NAME}[ \t]{{0,16}}=[ \t]{{0,64}}"""
    r"""(?:"(?:[^"\\]|\\.){0,65536}"|'""" + SINGLE + r"""')[ \t]{0,64}(?:\#[^\r\n]*)?(?=[\r\n]|\Z)|[^\r\n]+""",
    re.S,
)


def _encoding(raw: bytes) -> str:
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return "utf-32"
    if raw[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
        return "utf-16"
    if b"\0" in raw[:2]:
        return "utf-16-be" if raw[:1] == b"\0" else "utf-16-le"
    return "utf-8-sig" if raw.startswith(codecs.BOM_UTF8) else "utf-8"


def decoded(raw: bytes) -> str:
    """Decode strictly before filling stand-ins and writing the file back."""
    return raw.decode(_encoding(raw))


def readings(raw: bytes) -> list[str]:
    """What clients may print. An unmarked file can also be read in a Windows code page."""
    encoding = _encoding(raw)
    if encoding != "utf-8" or raw.isascii():
        return [raw.decode(encoding, "replace")]
    return list(dict.fromkeys(raw.decode(name, "replace") for name in ("utf-8", locale.getencoding(), "cp1252")))


def readable(raw: bytes) -> str:
    """A single reading for the client's secret scan."""
    try:
        return decoded(raw)
    except UnicodeDecodeError:
        return raw.decode("cp1252", "replace")


def unescaped(value: str, quote: str = '"') -> str:
    """What stands between quotes, as python-dotenv reads it."""
    if quote == "'":
        return re.sub(r"\\([\\'])", r"\1", value)
    return _ESCAPED_RE.sub(lambda m: _LETTERS.get(m[1], m[1]), value)


def statements(text: str) -> list[str]:
    """The file's assignments, comments and other lines, without what ends them."""
    return [m[0] for m in _STATEMENT_RE.finditer(text)]


def _within(quote: str, value: str) -> str | None:
    """The value between these quotes, or None when a reader would take something else."""
    if "\r" in value:  # node drops it
        return None
    if quote == '"':
        inside = value.replace("\n", "\\n")  # the one escape node knows, and the readers agree on
        fits = '"' not in value and not value.endswith("\\") and unescaped(inside) == value
        return f'"{inside}"' if fits else None
    if quote == "'":
        return None if "'" in value or "\\\\" in value or value.endswith("\\") else f"'{value}'"
    plain = "#" not in value and "\n" not in value and value == value.strip() and value[:1] not in ("'", '"', "`")
    return value if plain else None


def _agreed(value: str, preferred: str = "") -> str | None:
    """The value in a form each reader takes as it is, or None when there is none."""
    forms = (_within(quote, value) for quote in (preferred, "", '"' if "\n" in value else "'", "'", '"'))
    return next((form for form in forms if form is not None), None)


def is_misread(value: str) -> bool:
    """Whether a reader gives something else, however the value is written: python-dotenv replaces ``${NAME}``
    whatever the quotes, and node knows no escape but the line's end."""
    return "${" in value or _agreed(value) is None


def written(value: str, preferred: str = "") -> str:
    """The value as it stands after ``NAME=``: with the quotes it has, or none, when they do."""
    if (form := _agreed(value, preferred)) is not None:
        return form
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
    return f'"{escaped}"'


def each_statement(text: str, change: Callable[[str], str]) -> str:
    """The file with each of its statements changed."""
    return _STATEMENT_RE.sub(lambda m: change(m[0]), text)


def filled(text: str, vault: Vault) -> str:
    """Keep the spelling of existing values before filling new ones."""
    from .edited import filled_anew, put_back
    from .masking import Masker

    if vault.saved and "hidden_" in text:
        text = put_back(vault, Masker(vault).known, ".env", readable(vault.saved), text)
    return each_statement(text, lambda line: filled_line(line, partial(filled_anew, vault)))


def filled_line(line: str, fill: Callable[[str], str]) -> str:
    """A line of the file with its stand-ins filled, its value quoted when it has to be."""
    match = _LINE_RE.fullmatch(line)
    if match is None:
        return line if LINE_END_RE.search(changed := fill(line)) else changed
    quote = "" if match["bare"] is not None else '"' if match["double"] is not None else "'"
    raw = match["bare"] or match["double"] or match["single"] or ""
    plain = unescaped(raw, quote) if quote else raw
    value = fill(plain)
    if value == plain:
        return line
    after = " " if match["rest"].startswith("#") else ""  # without quotes, a comment needs a space before it
    return match["lead"] + written(value, quote) + after + match["rest"]


# Node takes backticks for quotes, python-dotenv does not.
_IN_BACKTICKS_RE = re.compile(r"(?m)^[ \t]*(?:export[ \t]+)?([A-Za-z_][\w.-]*)[ \t]*=[ \t]*`([^`]*)`")


def saved_pairs(text: str) -> list[tuple[str, str]]:
    """The names and values of a ``.env`` that are long enough to be hidden."""
    from ..checks.secrets import _parse_dotenv_line
    from .judging import is_blank, is_saved_credential, is_saved_password

    pairs = []
    for line in statements(text):
        if not (pair := _parse_dotenv_line(line)):
            continue
        pairs.append(pair)
        name, value = pair
        # Node ends a bare value at the first hash, even without a space.
        if "#" in value and not line.partition("=")[2].lstrip().startswith(("'", '"', "`")):
            short = value.partition("#")[0].rstrip()
            if len(short) >= 6 and is_saved_credential(name, short):
                pairs.append((name, short))
    pairs += _IN_BACKTICKS_RE.findall(text)
    return [
        (name, value) for name, value in pairs
        if value and (len(value) >= 6 or is_saved_password(name, value)) and not is_blank(value) and not value.startswith("${")
    ]


def writer_finished(path: Path) -> bool:
    """A paused writer can keep writing to the old inode after a rename on POSIX."""
    if sys.platform == "win32":
        return True  # replacement itself fails while the file is open
    elif sys.platform == "linux":
        import fcntl

        # A read lease is refused while any writer has the file open.
        with path.open("rb") as file:
            try:
                fcntl.fcntl(file, fcntl.F_SETOWN, 0)
                fcntl.fcntl(file, fcntl.F_SETLEASE, fcntl.F_RDLCK)
            except BlockingIOError:
                return False
            except OSError:
                pass  # network and shared folders have no leases: the file is still to be filled
        return True
    else:
        try:
            check = subprocess.run(["/usr/sbin/lsof", "-nP", "-Fa", "--", str(path)], capture_output=True, timeout=3)
        except subprocess.TimeoutExpired:
            return False
        return check.returncode in (0, 1) and not {b"aw", b"au"}.intersection(check.stdout.splitlines())


def swapped(one: Path, other: Path) -> bool:
    """Whether two files took each other's place at once, which not every system or disk can do."""
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True) if sys.platform != "win32" else None
    old, new = os.fsencode(one), os.fsencode(other)
    if sys.platform == "darwin" and libc:
        return bool(libc.renamex_np(old, new, 2) == 0)  # RENAME_SWAP
    if hasattr(libc, "renameat2") and libc:
        return bool(libc.renameat2(-100, old, -100, new, 2) == 0)  # AT_FDCWD, RENAME_EXCHANGE
    return False


def replace_text(path: Path, read: bytes, written: bytes) -> bool:
    """Whether the new text took the place of what was read, which must still be there."""
    staged = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    kept = False
    try:
        with os.fdopen(os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(written)
        if path.is_symlink() or path.read_bytes() != read:
            return False
        if not swapped(staged, path):
            os.replace(staged, path)
            return True
        kept = True  # what was there is now the staged file: another program may have saved it in between
        if writer_finished(staged) and staged.read_bytes() == read:
            kept = False
            return True
        if path.read_bytes() == written and swapped(staged, path):
            kept = not writer_finished(staged) or staged.read_bytes() != written
        return False
    finally:
        if kept:
            print(f"warning: {path} was saved by two programs at once; the other text is in {staged}", file=sys.stderr)
        else:
            staged.unlink(missing_ok=True)
