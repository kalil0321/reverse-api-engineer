"""The real values behind the stand-ins the model sees. They stay in a file of the run that only rae reads."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import shutil
import threading
import time
import uuid
from bisect import bisect_right
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote, quote_plus

from ..paths import get_app_dir
from .env_lines import decoded, filled, readings, replace_text, saved_pairs, writer_finished

STAND_IN = r"hidden_[a-z0-9_]{1,24}_[0-9a-f]{10}"
STAND_IN_RE = re.compile(STAND_IN + r"(?![0-9a-f])")
_MAX_VALUES = 20_000
NOT_KEPT = "[credential-not-kept]"
"""Stands for a value past the most a vault holds: nothing can put that one back."""
MISREAD = "misread"
"""Stands for a value in the ``.env`` that cannot be written so that python-dotenv and node both read it."""
# A value of the shortest length covers a whole piece, wherever in the text it starts.
_PIECE, _STEP = 6, 5
_SHORTEST = _PIECE + _STEP - 1
_LONGEST_PLAIN = 256
_DATE_RE = re.compile(r"\d{4}-\d\d-\d\d(?:T|%20|$)")
_DATE_AND_TIME_RE = re.compile(r"\d{4}-\d\d-\d\d[\d\s:.,+-]*(?:Z|UTC|GMT)?")
# Words and numbers side by side: nurse-job-10492, /search/page/2, 12.4.1.
_PLAIN_RE = re.compile(r"[-_.:/]?(?:[A-Za-z]+|[0-9]+)(?:(?:[-_.:/,|]|%2F|%3A)(?:[A-Za-z]+|[0-9]+))+/?")
# The name of a number in JSON, which may itself be in a text.
_JSON_KEY_RE = re.compile(r"""(?P<quote>\\{0,7}["'])\s{0,8}:\s{0,8}\Z""")
_SHORT_RE = re.compile(r"[^A-Za-z0-9]+")
# Not the end of a longer address, but what follows an escape: \\n, %3D, \\u003d.
_BEFORE_AN_EMAIL = r"(?:(?<![\w.+%-])|(?<=%[0-9A-Fa-f]{2})|(?<=\\[nrt])|(?<=\\u[0-9A-Fa-f]{4})" + "".join(
    rf"|(?<={word}[_-])" for word in ("cookies", "cookie", "session", "state", "storage", "auth", "login", "user", "account", "profile")
) + ")"
# Not the start of a longer domain, but a file may be named after an address.
_FILES = "jsonl?|txt|har|log|[ct]sv|db|sqlite3?|pickle|pkl|ya?ml|xml|html?|cookies?|session|state|bak|tmp|lock|env|toml|ini|gz|zip|pdf|png|jpe?g|dat"
_AFTER_AN_EMAIL = rf"(?![^\W_]|\.(?!(?:{_FILES})(?![\w-]))\w)"
_AT_RE = re.compile(r"@|%(?:25)*40|u0040|&#")
EMAIL_RE = re.compile(r"[\w.!#$%&'*+/=?^_`{|}~-]{1,64}@[\w-]+(?:\.[\w-]+)+")


def in_every_text(value: Any, change: Callable[[str], str]) -> Any:
    """Decoded JSON with each of its texts changed. A number the change applies to becomes a text."""
    if isinstance(value, str):
        return change(value)
    if isinstance(value, dict):
        return {change(key) if isinstance(key, str) else key: in_every_text(inner, change) for key, inner in value.items()}
    if isinstance(value, (list, tuple)):
        return [in_every_text(inner, change) for inner in value]
    if isinstance(value, int) and not isinstance(value, bool) and (changed := change(str(value))) != str(value):
        return changed
    return value


def is_distinctive(value: str) -> bool:
    """Whether a value can only be a credential wherever it shows up, unlike ``en-US`` or a word."""
    if any(c.isspace() for c in value) or "://" in value or _DATE_RE.match(value):
        return False
    if _PLAIN_RE.fullmatch(value) and sum(c.isdigit() for c in value) < 16:
        return False
    digit, lower, upper = any(c.isdigit() for c in value), any(c.islower() for c in value), any(c.isupper() for c in value)
    size = len(value)
    return size > 20 or (size >= 10 and digit and (lower or upper)) or (size >= 16 and lower and upper) or (size == 20 and digit)


def is_a_phrase(value: str) -> bool:
    """Whether several words are too particular to be anything else: long, or with a digit or a sign."""
    if not any(c.isspace() for c in value.strip()) or "://" in value or _DATE_AND_TIME_RE.fullmatch(value):
        return False
    return len(value) >= 16 or (len(value) >= _SHORTEST and any(not c.isalpha() and not c.isspace() for c in value))


def _is_a_plain_word(value: str) -> bool:
    """Whether a password is a word that a page may well hold elsewhere, such as ``sunshine`` or ``Sunshine``."""
    return len(value) < 6 or (value.isalpha() and (value.islower() or value.isupper() or value.istitle()))


def _is_a_particular_word(value: str) -> bool:
    """Whether what a site calls a password can be nothing else: a word with a digit or a sign, and no number or date."""
    if any(c.isspace() for c in value) or "://" in value or _DATE_RE.match(value):
        return False
    return 8 <= len(value) <= 128 and any(c.isalpha() for c in value) and not value.isalpha()


Found = tuple[int, int, str]  # where a value starts and ends in a text, and its stand-in


def _replaced(text: str, found: list[Found]) -> str:
    """The text with these values replaced. One may hold another, as an address and its token do: the longer one is replaced."""
    kept: list[Found] = []
    for start, end, stand_in in sorted(set(found), key=lambda one: (one[0], -one[1])):
        if text[start:end].isdigit():
            if text[max(start - 1, 0) : start].isdigit() or text[end : end + 1].isdigit():
                continue  # a part of a longer number
            if field := _JSON_KEY_RE.search(text, max(start - 40, 0), start):
                stand_in = field["quote"] + stand_in + field["quote"]
        if not kept or start >= kept[-1][1]:
            kept.append((start, end, stand_in))
        elif end - start > kept[-1][1] - kept[-1][0]:
            kept[-1] = (start, end, stand_in)
    parts, at = [], 0
    for start, end, stand_in in kept:
        parts += [text[at:start], stand_in]
        at = end
    return "".join(parts) + text[at:]


def spellings(value: str) -> set[str]:
    """The ways a page, a request or a program may write a value."""
    raw = value.encode("utf-8", "surrogatepass")
    whole = quote(raw, safe="")
    form = quote_plus(raw, safe="*").replace("~", "%7E")  # as a browser sends it
    percent = {whole, form, quote(raw), quote(raw, safe="!*'()"), quote_plus(raw), quote(whole, safe="")}
    escaped = json.dumps(value)[1:-1]
    twice = json.dumps(escaped)[1:-1]
    written = {
        value, escaped, twice, json.dumps(twice)[1:-1],  # JSON in JSON, in a log
        repr(value)[1:-1], value.replace("\\", "\\\\").replace("'", "\\'"),
        json.dumps(repr(value)[1:-1])[1:-1],
        value.replace("/", "\\/"),
        value.replace("/", "\\\\/"),
        html.escape(value),
        "".join(bytes([byte]).decode("cp1252", "ignore") or chr(byte) for byte in raw),  # as PowerShell 5 reads UTF-8
    }
    if "@" in value:
        percent.update((quote(raw, safe="+"), quote(raw, safe="@")))
        written.update(value.replace("@", sign) for sign in ("&#64;", "&#x40;", r"\u0040"))
    for signs in ("[<>&]", """[<>&'"=;`\\\\-]"""):
        upper = re.sub(signs, lambda m: f"\\u{ord(m[0]):04X}", value)
        written |= {upper, re.sub(signs, lambda m: f"\\u{ord(m[0]):04x}", value)}
    return written | percent | {re.sub("%[0-9A-F]{2}", lambda m: m[0].lower(), one) for one in percent} | _in_base64(raw)


def _in_base64(raw: bytes) -> set[str]:
    """The letters a value gives inside a longer text in base64, for each of the three places it may start at."""
    inside = set()
    for before in range(3):
        encoded = base64.b64encode(b"\0" * before + raw).decode().rstrip("=")
        whole = encoded[(0, 2, 3)[before] : len(encoded) if (before + len(raw)) % 3 == 0 else -1]
        inside |= {whole, whole.replace("+", "-").replace("/", "_")}
    return inside


def _key() -> bytes:
    """rae's own key, so that a value has the same stand-in in every run and its stand-in says nothing of it."""
    path = get_app_dir() / "stand-ins.key"
    try:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(secrets.token_bytes(32))
    except FileExistsError:
        pass
    key = path.read_bytes()
    return key if len(key) == 32 else secrets.token_bytes(32)  # another process is still writing it


class Vault:
    """Shared by rae and the browser's shield, each in its own process: values are only ever added, a line each."""

    def __init__(self, path: Path, key: bytes, env_file: Path | None = None, owner: BinaryIO | None = None) -> None:
        self.env_file = env_file
        self.saved: bytes | None = None
        self.path, self._hash_key, self.owner = path, key, owner
        self._stand_ins: dict[str, str] = {}
        self._values: dict[str, str] = {}
        self._read_to = 0
        self._spelled: dict[str, str] = {}
        self._pieces: dict[str, set[tuple[int, int]]] = {}  # where in a value it may be, and how long that value is
        self._alike: dict[str, str] = {}  # the last value that starts with each piece
        self._by_digest: dict[str, str] = {}
        self._phrases: dict[str, str] = {}  # the passwords hidden wherever they stand, in each spelling
        self._numbers: dict[str, str] = {}
        self._emails: dict[str, str] = {}  # those that sign in, in each spelling
        self._plain: dict[str, str] = {}
        self._plain_starts: set[str] = set()
        self._plain_sizes: list[int] = []
        self._lock = threading.RLock()

    @classmethod
    def create(cls, env_file: Path | None = None, *, run_id: str | None = None) -> Vault:
        from ..paths import _validate_path_component
        from ..runs.files import writer

        if run_id:
            _validate_path_component(run_id)
        folder = get_app_dir() / "vaults" / ((run_id + "-" if run_id else "") + uuid.uuid4().hex)
        folder.mkdir(parents=True, mode=0o700)
        path, key = folder / "values.jsonl", _key()
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            f.write(json.dumps({"key": key.hex(), "env": str(env_file.absolute()) if env_file else None}) + "\n")
        return cls(path, key, env_file, writer(folder))

    @classmethod
    def open(cls, path: Path) -> Vault:
        with open(path, encoding="utf-8") as f:
            entry = json.loads(f.readline())
        return cls(path, bytes.fromhex(entry["key"]), Path(entry["env"]) if entry.get("env") else None)

    def refresh(self, raw: bytes | None = None) -> None:
        """Learn credentials written since the last poll, including in a shell subprocess."""
        from .masking import Masker

        if raw is None:
            if not self.env_file or self.env_file.is_symlink():
                return
            try:
                raw = self.env_file.read_bytes()
            except FileNotFoundError:
                return
        if self.saved == raw:
            return
        masker, texts = Masker(self), readings(raw)
        for text in texts:
            for name, value in saved_pairs(text):
                self.hide(value, name, saved=True)
                if name.lower().endswith(("cookie", "cookies")) and "=" in value:
                    masker.cookies(value)
                elif name.lower().endswith(("auth", "authorization")) and " " in value:
                    masker.header("authorization", value)
        if not STAND_IN_RE.search(texts[0]):
            self.saved = raw

    def destroy(self) -> None:
        if self.owner:
            self.owner.close()
        shutil.rmtree(self.path.parent, ignore_errors=True)

    def _learn(self, stand_in: str, value: str, phrase: bool = False, login: bool = False) -> None:
        self._values[stand_in] = value
        if login:
            self._emails.update((way, stand_in) for way in spellings(value) if re.search(r"[@%&\\]", way))  # not in base64
        if phrase and value not in self._phrases:
            written = spellings(value)
            self._phrases.update((word, self._stand_ins.get(word, stand_in)) for word in written)
            for spelling in written:
                self._know(spelling, stand_in)
        if value in self._stand_ins:
            return
        self._stand_ins[value] = stand_in
        self._by_digest[stand_in[-10:]] = value
        # An exact value takes precedence over another credential's encoded spelling.
        for index in (self._phrases, self._spelled, self._plain):
            if value in index:
                index[value] = stand_in
        if value.isdigit() and 6 <= len(value) < _SHORTEST:  # a shorter one is a year or a price elsewhere
            self._numbers[value] = stand_in
        elif is_distinctive(value) or (value.isdigit() and len(value) >= _SHORTEST):
            for spelling in spellings(value) - self._emails.keys():
                self._know(spelling, stand_in)
        elif len(value) <= _LONGEST_PLAIN and not login:
            raw = value.encode("utf-8", "surrogatepass")
            for spelling in (value, json.dumps(value)[1:-1], quote(raw), quote_plus(raw)):
                self._plain.setdefault(spelling, stand_in)
                self._plain_starts.add(spelling[:4] if len(spelling) >= 4 else spelling[:1])
                if len(spelling) not in self._plain_sizes:
                    self._plain_sizes = sorted([*self._plain_sizes, len(spelling)], reverse=True)

    def _know(self, spelling: str, stand_in: str) -> None:
        size = len(spelling)
        if size < _SHORTEST or spelling in self._spelled:
            return
        self._spelled[spelling] = stand_in
        # Tokens of a kind start alike and may end alike: it is looked up by the part the fewest others share.
        other = self._alike.get(spelling[:_PIECE], "")
        self._alike[spelling[:_PIECE]] = spelling
        differs = next((at for at, (one, two) in enumerate(zip(spelling, other, strict=False)) if one != two), 0)
        starts = {0, min(differs, size - _SHORTEST), size - _SHORTEST}
        places = [[(spelling[at : at + _PIECE], at) for at in range(start, start + _STEP)] for start in starts]
        for piece, at in min(places, key=lambda place: sum(len(self._pieces.get(piece, ())) for piece, _ in place)):
            self._pieces.setdefault(piece, set()).add((at, size))

    @property
    def has_plain(self) -> bool:
        """Whether it knows values that are common words elsewhere."""
        with self._lock:
            self._catch_up()
            return bool(self._plain)

    def may_hold_plain(self, text: str) -> bool:
        """Whether one of them may be in a text. Looking for many words takes longer than looking for the names."""
        with self._lock:
            return len(self._plain) > 8 or any(word in text for word in self._plain)

    def plain_at(self, text: str, start: int) -> tuple[int, str] | None:
        """The end and the stand-in of a known common value that stands whole at this place."""
        if text[start : start + 4] not in self._plain_starts and text[start : start + 1] not in self._plain_starts:
            return None
        for size in self._plain_sizes:
            end = start + size
            if (stand_in := self._plain.get(text[start:end])) and not (after := text[end : end + 1]).isalnum() and after not in ("_", "-"):
                return min(end, len(text)), stand_in
        return None

    def knows(self, value: str) -> bool:
        with self._lock:
            self._catch_up()
            return value in self._stand_ins

    def in_part(self, value: str) -> bool:
        """Whether a value of the ``.env`` holds a known one."""
        with self._lock:
            return any(len(known) >= 4 and known in value for known in self._stand_ins)

    def whole(self, text: str, end: int) -> int:
        """Where to cut a text at the latest, up to ``end``: neither inside a known value nor after the start of one still to come."""
        with self._lock:
            self._catch_up()
            known = sorted({*self._spelled, *self._plain, *self._numbers, *self._emails})
        longest, starts = max(map(len, known), default=0), {spelling[:3] for spelling in known}
        for start in range(max(len(text) - longest + 1, 0), len(text)):
            if start + 3 <= len(text) and text[start : start + 3] not in starts:
                continue
            at = bisect_right(known, tail := text[start:])
            if at < len(known) and known[at].startswith(tail):
                end = min(end, start)
                break
        for spelling in known:  # the others hold no space, where a text is cut
            if any(c.isspace() for c in spelling) and (start := text.find(spelling, max(end - len(spelling) + 1, 0), end + len(spelling))) >= 0:
                end = min(end, start)
        return end

    def _catch_up(self) -> None:
        """Reads what the other process added."""
        try:
            if self.path.stat().st_size <= self._read_to:
                return
            with open(self.path, "rb") as f:
                f.seek(self._read_to)
                new = f.read()
        except OSError:
            return
        whole = new[: new.rfind(b"\n") + 1]  # the last line may still be on its way
        self._read_to += len(whole)
        for line in whole.splitlines():
            entry = json.loads(line)
            if "stand_in" in entry:
                self._learn(entry["stand_in"], entry["value"], entry.get("phrase", False), entry.get("login", False))

    def hide(self, value: str, label: str, *, saved: bool = False, login: bool = False) -> str:
        """The stand-in for a value, the same each time. The name it goes by tells a password from a setting.

        ``saved`` for what the client's .env holds: a password there is one, even written like a name or a path.
        ``login`` for the address of a sign-in, hidden wherever it stands."""
        from .judging import is_saved_credential, is_saved_password, is_written_out, names_a_credential, names_a_password

        if not value or STAND_IN_RE.search(value) or value == NOT_KEPT:
            return value
        with self._lock:
            self._catch_up()
            phrase = is_a_phrase(value) and (names_a_credential(label) or label.lower() == "pass")
            if saved:
                phrase = phrase or (is_saved_password(label, value) and not _is_a_plain_word(value))
            else:
                phrase = phrase or (names_a_password(label) and _is_a_particular_word(value) and is_written_out(label, value))
            phrase = phrase and not value.isdigit()
            known = self._stand_ins.get(value)
            if saved and value.isdigit() and not known and not is_saved_credential(label, value):
                return value
            if known and (not phrase or value in self._phrases) and (not login or value in self._emails):
                return known
            digest = hmac.new(self._hash_key, value.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()[:10]
            name = _SHORT_RE.sub("_", label).strip("_").lower()[:24].strip("_") or "value"
            stand_in = known or f"hidden_{name}_{digest}"
            if not known and len(self._stand_ins) >= _MAX_VALUES:
                return NOT_KEPT
            self._learn(stand_in, value, phrase, login)
            line = json.dumps({"stand_in": stand_in, "value": value, "phrase": phrase, "login": login}) + "\n"
            with os.fdopen(os.open(self.path, os.O_WRONLY | os.O_APPEND), "wb") as f:
                f.write(line.encode())
            return stand_in

    def holds_phrase(self, text: str) -> bool:
        """Whether a known password that is no plain word is in a text."""
        with self._lock:
            self._catch_up()
            return any(spelling in text for spelling in self._phrases)

    def without_known(self, text: str, *, phrases: bool = False, also: Iterable[Found] = (), up_to_date: bool = False) -> str:
        """The text with every known value that cannot be anything else replaced, however it is encoded.

        ``phrases`` for the passwords that are no plain word too, and ``also`` for the values found otherwise.
        ``up_to_date`` when what the other process added has just been read."""
        if len(text) < 4:
            return text
        with self._lock:
            if not up_to_date:
                self._catch_up()
            found = [*also, *self._occurrences(text)]
            for spelling, stand_in in self._phrases.items() if phrases else ():
                if spelling in text:
                    found += [(m.start(), m.end(), stand_in) for m in re.finditer(re.escape(spelling), text)]
        return _replaced(text, found) if found else text

    def _occurrences(self, text: str) -> list[Found]:
        """Where known values are. Any long one covers one of the pieces of the text read every few letters."""
        pieces, found = self._pieces, []
        for at in range(0, len(text) - _PIECE + 1, _STEP) if pieces else ():
            if (piece := text[at : at + _PIECE]) in pieces:
                for offset, size in pieces[piece]:  # values of one length cost one look, however many they are
                    start = at - offset
                    if start >= 0 and (stand_in := self._spelled.get(text[start : start + size])):
                        found.append((start, start + size, stand_in))
        for number, stand_in in self._numbers.items():
            if number in text:
                found += [(m.start(), m.end(), stand_in) for m in re.finditer(number, text)]
        for email, stand_in in self._emails.items() if self._emails and _AT_RE.search(text) else ():
            if email in text:
                around = rf"{_BEFORE_AN_EMAIL}{re.escape(email)}{_AFTER_AN_EMAIL}"
                found += [(m.start(), m.end(), stand_in) for m in re.finditer(around, text)]
        return found

    def fill(self, text: str) -> str:
        """The text with the real values back in place of their stand-ins."""
        with self._lock:
            self._catch_up()
            return STAND_IN_RE.sub(lambda m: self._values.get(m[0]) or self._by_digest.get(m[0][-10:], m[0]), text)


class EnvFiller:
    """Puts the real values in the client's ``.env`` as soon as the agent has written it with stand-ins."""

    def __init__(self, vault: Vault, env_file: Path) -> None:
        self.vault, self.env_file = vault, env_file
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._watch, name="rae-env-filler", daemon=True)
        self._seen: bytes | None = None
        self._ended = False
        self.left_over: list[tuple[Path, str]] = []

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> list[tuple[Path, str]]:
        """Fills the file a last time, once for good. Gives what the client is left with that keeps it from working:
        its stand-ins, and ``MISREAD`` for a value some readers change, with the file each is in."""
        if self._done.is_set():
            return self.left_over
        self._done.set()
        try:
            if self._thread.is_alive():
                self._thread.join(timeout=5)
            self._seen = None
            for _ in range(20):  # Windows refuses to replace a file that another program still reads
                if self.fill():
                    break
                time.sleep(0.1)
        finally:
            self._ended = True
            self.left_over = self.left()
        return self.left_over

    def left(self) -> list[tuple[Path, str]]:
        """What is in the client's files now. A stand-in works only in ``.env``, and only when rae knows its value."""
        from .unresolved import remaining

        return remaining(self.env_file, self.vault)

    def _watch(self) -> None:
        while not self._done.wait(0.1):
            self.fill()

    def fill(self) -> bool:
        """Whether the file holds its real values, or has none to get."""
        if self._ended:
            return True
        try:
            before = self.env_file.lstat()
            if self.env_file.is_symlink() or not self.env_file.is_file():
                return True
            read = self.env_file.read_bytes()
            if read == self._seen:
                return True
            self.vault.refresh(read)
            text = decoded(read)
            full = filled(text, self.vault)
            if full != text:
                written = full.encode("utf-8")
                self.vault.refresh(written)
                if self._thread.ident is not None and not writer_finished(self.env_file):
                    return False
                current = self.env_file.lstat()
                if not os.path.samestat(before, current) or before.st_ctime_ns != current.st_ctime_ns:
                    return False
                if self._ended or not replace_text(self.env_file, read, written):
                    return False  # written again meanwhile
                read = written
            self._seen = read
            return True
        except FileNotFoundError:
            return True
        except (OSError, UnicodeDecodeError):  # held by another program, or being written
            return False
