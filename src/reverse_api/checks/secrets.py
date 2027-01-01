"""Post-generation scan for hardcoded credentials in generated client outputs."""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, unquote_plus, urlsplit

from ..privacy.env_lines import ASSIGN_RE, SINGLE, readable, readings, saved_pairs, statements, unescaped
from ..system.files import names_another
from .vocabulary import (
    BINARY_EXTENSIONS,
    CAPTURED_COOKIE_NAMES,
    CREDENTIAL_TAILS,
    CREDENTIAL_WORDS,
    DOCUMENTATION_HOSTS,
    EXCLUDED_DIRS,
    EXCLUDED_FILENAMES,
    PLACEHOLDER_WORDS,
    TRIVIAL_ENV_VALUES,
)

_MAX_FILE_BYTES = 2 * 1024 * 1024
_MIN_ENV_VALUE_LEN = 8
_MIN_LITERAL_LEN = 20
_NAME_PART_RE = re.compile(r"[A-Z]{1,128}(?![a-z])|[A-Z]?[a-z]{1,128}|[0-9]{1,128}")
# Every quantifier is bounded and every token pattern starts at a token boundary, so a line scans in linear time.
_MAX_TOKEN = 8192
# A string holding the name of an environment variable, such as "ACME_SESSION_COOKIE", rather than its value.
_ENV_VAR_NAME_RE = re.compile(r"[A-Z][A-Z0-9]{0,63}(?:_[A-Z0-9]{1,64}){1,32}")
# <token>, ‹secret:1›, ${ACME_TOKEN}, xxxx, ****, and a value cut short with an ellipsis.
_PLACEHOLDER_RE = re.compile(r"^<[^<>]{1,256}>$|^\u2039[^\u2039\u203a]{1,256}\u203a$|^\$\{[^{}]{1,256}\}$|[xX]{4}|\*{3}|\.\.\.|\u2026")
_NON_WORD_RE = re.compile(r"[^a-z0-9]")
# {name}, {os.environ.get('ACME_TOKEN')}, ${ACME_TOKEN}, $env:ACME_TOKEN, #{token}, %s, %(token)s
_INTERPOLATION_RE = re.compile(r"\{[^{}\n]{0,256}\}|\$[A-Za-z_{(]|#\{|%(?:[sdvq]|\(\w{1,64}\)[sdvq])")
_DOUBLE_QUOTED_RE = re.compile(r'"((?:[^"\\]|\\.){0,65536})"', re.S)
_SINGLE_QUOTED_RE = re.compile(f"'({SINGLE})'")
_INLINE_COMMENT_RE = re.compile(r"\s#")
_COOKIE_PAIR_RE = re.compile(r"\s{0,16}[A-Za-z0-9_.-]{1,128}=(?!=)")
_WORD_SPLIT_RE = re.compile(r"[\s,]+")
_URL_PATTERN = r"\bhttps?://[^\s\"'`<>]"
_URL_RE = re.compile(_URL_PATTERN + "{1,4096}", re.IGNORECASE)
_REQUEST_URL_START_RE = re.compile(r"\bhttps?://", re.IGNORECASE)
_REQUEST_AUTHORITY_END_RE = re.compile(r"[/?#\s\"`<>]")
_REQUEST_URL_END_RE = re.compile(r"[\s\"'`<>]")
_BARE_PATH_RE = re.compile(r"^/[A-Za-z0-9._~:/-]{0,4096}$")
_MIME_TYPE_RE = re.compile(r"^(?:application|text|image|audio|video|multipart)/[A-Za-z0-9.+-]{1,128}$")

_JWT_RE = re.compile(
    rf"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{{10,{_MAX_TOKEN}}}\.eyJ[A-Za-z0-9_-]{{10,{_MAX_TOKEN}}}\.[A-Za-z0-9_-]{{10,{_MAX_TOKEN}}}"
)
# Token characters, and % for a token copied URL-encoded.
_BEARER_RE = re.compile(rf"\bBearer\s{{1,16}}([A-Za-z0-9._~+/=%-]{{16,{_MAX_TOKEN}}})", re.IGNORECASE)
_PREFIX_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,1024}\b")),
    ("GitHub token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,1024}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,1024}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,1024}\b")),
    ("API key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,1024}\b")),
)
# A name and the opening quote of the string assigned to it: `NAME = "v"`, `"name": "v"`, `name: str = "v"`,
# `name := "v"`, `'name' => 'v'`. A header's name keeps its hyphens: the last part of X-Session-Id says nothing alone.
# Names are possessive (`}+`): giving characters back never helps, and would make a long hyphenated line slow.
_ASSIGNMENT_RE = re.compile(
    r"""(?<![A-Za-z0-9_$])(?P<name>[A-Za-z_$][A-Za-z0-9_$-]{0,127}+)["']?\]?(?::\s{0,8}[A-Za-z_][\w.\[\]|,]{0,64})?"""
    r"""\s{0,16}(?::=|=>|[:=])\s{0,16}[rRbBuUfF]{0,2}(?P<quote>["'`])"""
)
# A name and the opening quote of the string passed after it: `Header.Set("name", "v")`, `cookies.set('name', 'v')`,
# `curl_easy_setopt(curl, CURLOPT_COOKIE, "v")`.
_ARGUMENT_RE = re.compile(
    r"""(?:\(\s{0,8}(?P<name_quote>["'`])(?P<name>[A-Za-z_][A-Za-z0-9_-]{0,127}+)(?P=name_quote)|\b(?P<option>CURLOPT_[A-Z0-9_]{1,64}+))"""
    r"""\s{0,16},\s{0,16}[rRbBuUfF@$]{0,2}(?P<quote>["'`])"""
)
# A whole header in one string: `"X-Api-Key: v"`, as PHP, C and curl take it. The space tells it from a key such as "session:42".
_HEADER_LINE_RE = re.compile(r"""(?P<quote>["'`])(?P<name>[A-Za-z][A-Za-z0-9_-]{0,127}+):\s{1,8}""")


@dataclass(frozen=True)
class SecretFinding:
    """A suspected hardcoded credential, or on line 0 a client that could not be scanned.

    No value is stored, and ``path`` masks any known value in its name.
    """

    path: Path
    line: int
    reason: str


def _is_placeholder(value: str) -> bool:
    low = value.lower().strip()
    # AWS documents its keys with values such as AKIAIOSFODNN7EXAMPLE.
    if _PLACEHOLDER_RE.search(value.strip()) or low.endswith("example"):
        return True
    words = _NON_WORD_RE.split(low)
    squashed = low.replace("_", "").replace("-", "")
    # your-key-here, valid-token-here
    return words[-1] == "here" or bool(PLACEHOLDER_WORDS & set(words)) or "changeme" in squashed or "replaceme" in squashed


def reads_as_credential(name: str) -> bool:
    parts = [part.lower() for part in _NAME_PART_RE.findall(name) if not part.isdigit()]
    if not parts:
        return False
    # session_id, sessionId
    if parts[-1] == "id" and len(parts) > 1 and parts[-2] in ("session", "sess"):
        return True
    forms = {parts[-1], parts[-1].removesuffix("s")}
    if forms & CREDENTIAL_WORDS or any(form.endswith(CREDENTIAL_TAILS) for form in forms):
        return True
    return "".join(part.lower() for part in _NAME_PART_RE.findall(name)).endswith(CAPTURED_COOKIE_NAMES)


def _is_cookie_name(name: str) -> bool:
    parts = _NAME_PART_RE.findall(name)
    return bool(parts) and parts[-1].lower() in ("cookie", "cookies")


def _url_secret(url: str) -> str | None:
    """The URL's userinfo, or a credential-named parameter's value in its query or fragment, as written, if it looks real."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        userinfo = [parts.username or "", parts.password or ""]
    except ValueError:
        # The error would quote the URL. One that does not parse counts when it has userinfo.
        return re.split(r"[/?#]", url.partition("://")[2], maxsplit=1)[0].rpartition("@")[0] or None
    if host in DOCUMENTATION_HOSTS or host.endswith(tuple(f".{h}" for h in DOCUMENTATION_HOSTS)):
        return None
    # Each value is judged alone: a placeholder in one parameter says nothing of another.
    params = [pair.partition("=") for pair in f"{parts.query}&{parts.fragment}".split("&")]
    for part in userinfo:
        if _looks_like_secret(part, _MIN_ENV_VALUE_LEN):
            return part
    for name, _, value in params:
        if reads_as_credential(unquote_plus(name)) and _looks_like_secret(value, _MIN_ENV_VALUE_LEN):
            return value
    return None


def _is_url(value: str) -> bool:
    return value.lower().startswith(("http://", "https://"))


def _is_credential_free_url(value: str) -> bool:
    return _is_url(value) and _url_secret(value) is None


def _is_interpolated(value: str) -> bool:
    return bool(_INTERPOLATION_RE.search(value))


def _is_nontrivial_env_value(value: str) -> bool:
    if len(value) < _MIN_ENV_VALUE_LEN:
        return False
    if value.isdigit() or value.lower() in TRIVIAL_ENV_VALUES:
        return False
    if _is_placeholder(value) or _is_credential_free_url(value):
        return False
    if _BARE_PATH_RE.match(value) or _MIME_TYPE_RE.match(value.lower()):
        return False
    return True


class _Unscannable(Exception):
    """A file the scan does not read. The message says why and never holds the file's content."""


def _is_real_dir(path: str) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and not names_another(st)


def _read_bounded(path: str) -> bytes:
    """Up to one byte past the size limit of a regular file, never through a link: a FIFO or a device is not opened."""
    try:
        st = os.lstat(path)
        if names_another(st) or not stat.S_ISREG(st.st_mode):
            raise _Unscannable("not a regular file")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as f:
            # The file may have been swapped since lstat.
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise _Unscannable("not a regular file")
            return f.read(_MAX_FILE_BYTES + 1)
    except OSError:
        raise _Unscannable("unreadable") from None


def _looks_like_secret(value: str, min_len: int) -> bool:
    return (
        len(value) >= min_len
        and not any(c.isspace() for c in value)
        and not _is_placeholder(value)
        and not _is_interpolated(value)
        and not _is_credential_free_url(value)
    )


def _mixes_letters_and_digits(value: str) -> bool:
    return any(c.isdigit() for c in value) and any(c.isalpha() for c in value)


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _unquote_word(word: str) -> str:
    """Strip one pair of matching quotes around a token, or around the value in a ``name="value"`` parameter."""
    if (m := _COOKIE_PAIR_RE.match(word)) and len(word) - m.end() >= 2:
        rhs = word[m.end() :]
        if rhs[0] == rhs[-1] and rhs[0] in ("'", '"'):
            return rhs[1:-1]
    return _strip_quotes(word)


def _literal_secret(value: str, min_len: int, *, cookie: bool, mixed: bool = False) -> str | None:
    """Judged part by part, so a hardcoded part is found beside an interpolated one: a cookie's values, a header's words.

    With ``mixed``, only a part with both letters and digits counts."""
    if cookie:
        # A cookie's values are short; Base64 padding elsewhere is no cookie pair.
        pairs = [(m.end() if (m := _COOKIE_PAIR_RE.match(part)) else 0, part) for part in value.split(";")]
        words, min_len = [_strip_quotes(part[start:].strip()) for start, part in pairs], _MIN_ENV_VALUE_LEN
    else:
        words = [_unquote_word(part) for part in _WORD_SPLIT_RE.split(value) if part]
    for word in words:
        if mixed and not _mixes_letters_and_digits(word):
            continue
        if _looks_like_secret(word, min_len) and not _ENV_VAR_NAME_RE.fullmatch(word):
            return word
    return None


def _preceding_slashes(line: str, pos: int, floor: int = 0) -> int:
    slashes = 0
    i = pos - 1
    while i >= floor and line[i] == "\\":
        slashes += 1
        i -= 1
    return slashes


def _closing_quote(line: str, start: int, quote: str, *, escaped: bool) -> tuple[int, int]:
    """Return ``(value_end, next_pos)`` for a string opened by ``quote`` at ``start - 1``."""
    if escaped:
        end = line.find(quote, start)
        if end < 0:
            return len(line), len(line)
        value_end = end - 1 if _preceding_slashes(line, end, start) % 2 == 1 else end
        return value_end, end + 1
    pos = start
    while (end := line.find(quote, pos)) >= 0:
        if _preceding_slashes(line, end, start) % 2 == 0:
            return end, end + 1
        pos = end + 1
    return len(line), len(line)


def _named_strings(pattern: re.Pattern[str], line: str) -> Iterator[tuple[str, str]]:
    """Each name ``pattern`` finds on the line with the quoted string it is given, whole however long, in linear time."""
    pos = 0
    while match := pattern.search(line, pos):
        quote = match["quote"]
        escaped = _preceding_slashes(line, match.start("quote")) % 2 == 1
        end, next_pos = _closing_quote(line, match.end(), quote, escaped=escaped)
        groups = match.groupdict()
        raw = line[match.end() : end]
        yield groups["name"] or groups["option"], raw if escaped else raw.replace(f"\\{quote}", quote)
        pos = next_pos


def _parse_dotenv_line(line: str) -> tuple[str, str] | None:
    """A dotenv line's key and value, without its quotes or a trailing comment, or None when it assigns nothing."""
    match = ASSIGN_RE.match(line)
    if match is None:
        return None
    # The space before a comment stays, so `KEY= # note` is empty.
    raw = line[match.end() :]
    value = raw.lstrip()
    if value[:1] not in ('"', "'"):
        return match["key"], _INLINE_COMMENT_RE.split(raw, maxsplit=1)[0].strip()
    quoted = (_DOUBLE_QUOTED_RE if value[0] == '"' else _SINGLE_QUOTED_RE).match(value)
    # An unclosed quote runs to the end of the line.
    return match["key"], unescaped(quoted[1], value[0]) if quoted else value[1:].strip()


def _is_dotenv_style(name: str) -> bool:
    return name.startswith(".env") or name.endswith(".env")


def _load_env_secrets(scripts_dir: Path) -> list[tuple[str, str]]:
    """Only credentials matter for the code scan. A setting such as production can appear in code."""
    try:
        content = readable(_read_bounded(str(scripts_dir / ".env"))[:_MAX_FILE_BYTES])
    except _Unscannable:
        return []
    secrets = []
    for line in statements(content):
        if pair := _parse_dotenv_line(line):
            key, value = pair
            if _url_secret(value) if _is_url(value) else reads_as_credential(key) and _is_nontrivial_env_value(value):
                secrets.append(pair)
    return sorted(secrets, key=lambda item: len(item[1]), reverse=True)


def _iter_scannable_files(scripts_dir: Path) -> Iterator[Path]:
    """Files under ``scripts_dir``, in order. Dependency folders and links are pruned before the walk enters them."""
    for dirpath, dirnames, filenames in os.walk(scripts_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS and _is_real_dir(os.path.join(dirpath, d)))
        for name in sorted(filenames):
            if name not in EXCLUDED_FILENAMES and os.path.splitext(name)[1].lower() not in BINARY_EXTENSIONS:
                yield Path(dirpath, name)


def _read_text(path: Path) -> str:
    raw = _read_bounded(str(path))
    if len(raw) > _MAX_FILE_BYTES:
        raise _Unscannable("over 2 MiB")
    if b"\x00" in raw:
        raise _Unscannable("binary")
    # Credentials are ASCII, so a file in another encoding is still scanned whole.
    return raw.decode("utf-8", errors="replace")


def _read_text_lines(path: Path) -> list[str]:
    return _read_text(path).splitlines()


def _match_line_pattern(line: str, *, dotenv_style: bool = False) -> tuple[str, str] | None:
    """A high-confidence secret category name and the literal it found, if any match on the line embeds one."""
    for m in _JWT_RE.finditer(line):
        if not _is_placeholder(m[0]):
            return "JWT token", m[0]
    for m in _BEARER_RE.finditer(line):
        # Followed by interpolation, the literal is only the start of the token.
        if not _INTERPOLATION_RE.match(line, m.end()) and _looks_like_secret(m[1], 16):
            return "Bearer token", m[1]
    for label, pattern in _PREFIX_PATTERNS:
        for m in pattern.finditer(line):
            if not _is_placeholder(m[0]):
                return label, m[0]
    for m in _URL_RE.finditer(line):
        if secret := _url_secret(m[0]):
            return "URL with credentials", secret
    # Two strings side by side, or a word and a colon, can be prose or a list of field names: there the value must mix
    # letters and digits, as generated credentials do.
    for pattern, mixed in ((_ASSIGNMENT_RE, False), (_ARGUMENT_RE, True), (_HEADER_LINE_RE, True)):
        for name, value in _named_strings(pattern, line):
            if reads_as_credential(name) and (
                secret := _literal_secret(value, _MIN_LITERAL_LEN, cookie=_is_cookie_name(name), mixed=mixed)
            ):
                return "hardcoded credential literal", secret
    # A dotenv file holds its values unquoted.
    pair = _parse_dotenv_line(line) if dotenv_style else None
    if pair and reads_as_credential(pair[0]) and (secret := _literal_secret(pair[1], _MIN_ENV_VALUE_LEN, cookie=_is_cookie_name(pair[0]))):
        return "hardcoded credential literal", secret
    return None


class _Masker:
    """Shows a file name or a dotenv key with every value the scan knows of, or found, replaced, each name once per scan."""

    def __init__(self, env_secrets: list[tuple[str, str]]) -> None:
        self.values = {value for _, value in env_secrets}
        self._shown: dict[str, str] = {}

    def __call__(self, text: str) -> str:
        if text not in self._shown:
            shown = text
            for value in sorted(self.values, key=len, reverse=True):
                shown = shown.replace(value, "***")
            for pattern in (_JWT_RE, *(p for _, p in _PREFIX_PATTERNS)):
                shown = pattern.sub("***", shown)
            self._shown[text] = shown
        return self._shown[text]


# A finding before its names are masked: the path, the line, and the .env key or the category.
_Found = tuple[Path, int, str | None, str]


def _scan_lines(path: Path, lines: list[str], env_secrets: list[tuple[str, str]], masker: _Masker) -> Iterator[_Found]:
    dotenv_style = _is_dotenv_style(path.name)
    for lineno, line in enumerate(lines, start=1):
        key = next((key for key, value in env_secrets if value in line), None)
        if key is not None:
            yield path, lineno, key, ""
        elif match := _match_line_pattern(line, dotenv_style=dotenv_style):
            masker.values.add(match[1])
            yield path, lineno, None, match[0]


def scan_output_dir(script_path: str | Path) -> list[SecretFinding]:
    """Scan the client at ``script_path`` and the files beside it for leaked secrets, the client first.

    Given a folder instead, scan that folder alone.

    ``.env`` and ``.gitignore`` are intentionally excluded because ``.env`` is
    where generated clients store live captured credentials. Any credential
    from ``.env`` appearing literally in another file (including
    ``.env.example``) is flagged, along with high-confidence secret literals.

    A client that cannot be scanned is a finding of its own, on line 0. Other files that cannot be are skipped,
    and a missing client is left to the caller.
    """
    target = Path(script_path)
    client: Path | None = None
    if _is_real_dir(str(target)):
        scripts_dir = target
    elif not os.path.lexists(target):
        return []
    else:
        client, scripts_dir = target, target.parent
        # A folder that is a link leads outside the run.
        if not _is_real_dir(str(scripts_dir)):
            return [SecretFinding(path=Path(_Masker([])(str(client))), line=0, reason="its folder is a link")]

    env_secrets = _load_env_secrets(scripts_dir)
    masker = _Masker(env_secrets)
    found: list[_Found] = []
    if client is not None:
        try:
            found.extend(_scan_lines(client, _read_text_lines(client), env_secrets, masker))
        except _Unscannable as e:
            found.append((client, 0, None, str(e)))
    for path in _iter_scannable_files(scripts_dir):
        if path == client:
            continue
        try:
            lines = _read_text_lines(path)
        except _Unscannable:
            continue
        found.extend(_scan_lines(path, lines, env_secrets, masker))
    # Masked last, so a name never shows a literal found anywhere in the scan.
    return [
        SecretFinding(path=Path(masker(str(path))), line=line, reason=f"value from .env ({masker(key)})" if key else reason)
        for path, line, key, reason in found
    ]


def _mask_userinfo(address: str, secrets: set[str]) -> str:
    """Replace URL userinfo (``user:pass@`` or ``token@``) and record its parts as secrets."""
    scheme, sep, rest = address.partition("://")
    if not sep:
        return address
    match = re.match(r"[^/\s]*", rest)
    authority = match.group(0) if match else ""
    tail = rest[len(authority) :]
    userinfo, at, host = authority.rpartition("@")
    if not at or not userinfo:
        return address
    user, colon, password = userinfo.partition(":")
    for part in (user, password):
        if part:
            secrets.add(part)
            if (decoded := unquote(part)) != part:
                secrets.add(decoded)
    masked = f"{'***' if user else ''}:{'***' if password else ''}" if colon else "***"
    return f"{scheme}{sep}{masked}@{host}{tail}"


def _request_url_spans(text: str) -> Iterator[tuple[int, int]]:
    """HTTP(S) URL spans inside a request field, keeping RFC-valid apostrophes inside userinfo."""
    at = 0
    while (start := _REQUEST_URL_START_RE.search(text, at)) is not None:
        authority = _REQUEST_AUTHORITY_END_RE.search(text, start.end())
        next_url = _REQUEST_URL_START_RE.search(text, start.end())
        authority_end = min((m.start() for m in (authority, next_url) if m), default=len(text))
        credentials = text.rfind("@", start.end(), authority_end)
        body = credentials + 1 if credentials >= 0 else start.end()
        stop = _REQUEST_URL_END_RE.search(text, body)
        following = _REQUEST_URL_START_RE.search(text, body)
        at = min((m.start() for m in (stop, following) if m), default=len(text))
        yield start.start(), at


def _mask_pairs(pairs_text: str, secrets: set[str]) -> str:
    pairs = []
    for part in pairs_text.split("&"):
        name, _, value = part.partition("=")
        if value and "://" not in name and not any(c.isspace() for c in name) and reads_as_credential(unquote_plus(name)):
            secrets.add(value)
            part = f"{name}=***"
        pairs.append(part)
    return "&".join(pairs)


def _mask_url(url: str, secrets: set[str]) -> str:
    """Mask userinfo, query credentials, and fragment credentials in a single URL."""
    base, hashmark, fragment = url.partition("#")
    address, mark, query = base.partition("?")
    address = _mask_userinfo(address, secrets)
    tail = hashmark + _mask_pairs(fragment, secrets) if hashmark else ""
    masked_query = _fields_masked(query, secrets) if query.lstrip()[:1] in ("{", "[") else _mask_pairs(query, secrets)
    return address + mark + masked_query + tail


def _mask_urls(text: str, secrets: set[str]) -> str:
    """Mask credentials in every HTTP(S) URL span inside ``text``."""
    if _REQUEST_URL_START_RE.match(text) and not any(c.isspace() for c in text) and _REQUEST_URL_START_RE.search(text, 8) is None:
        return _mask_url(text, secrets)
    pieces: list[str] = []
    at = 0
    for start, end in _request_url_spans(text):
        pieces.append(text[at:start])
        pieces.append(_mask_url(text[start:end], secrets))
        at = end
    if not pieces:
        return text
    pieces.append(text[at:])
    return "".join(pieces)


def _fields_masked(text: str, secrets: set[str]) -> str:
    """A request's body or address with the value of each field named like a credential replaced."""
    try:
        data = json.loads(text)
    except ValueError:
        masked_text = _mask_urls(text, secrets)
        if _REQUEST_URL_START_RE.match(text.lstrip()):
            return masked_text
        return _mask_pairs(masked_text, secrets)

    def masked(value: Any, credential: bool = False) -> Any:
        if isinstance(value, dict):
            value = {key: masked(item, credential or reads_as_credential(key)) for key, item in value.items()}
        elif isinstance(value, list):
            value = [masked(item, credential) for item in value]
        elif isinstance(value, str):
            if credential and value:
                secrets.add(value)
            value = _mask_urls(value, secrets)
        # Collect the contents before hiding the whole credential field.
        return "***" if credential and value else value

    hidden = masked(data)
    return json.dumps(hidden, ensure_ascii=False) if hidden != data else text


def without_secrets(value: Any, scripts_dir: Path) -> Any:
    """JSON data with credentials from ``scripts_dir/.env`` and example requests replaced in every text."""
    found: set[str] = set()

    def mask_requests(item: Any, name: str = "") -> Any:
        if isinstance(item, str) and name in ("url", "body", "request"):
            return _fields_masked(item, found)
        if isinstance(item, dict):
            return {key: mask_requests(inner, key) for key, inner in item.items()}
        return [mask_requests(inner) for inner in item] if isinstance(item, list) else item

    # A note can quote a credential before the request that identifies it.
    masked = mask_requests(value)
    # A short value, such as token=1, is masked in its request only: it would match all over the report.
    secrets = {secret for _, secret in _load_env_secrets(scripts_dir)} | {secret for secret in found if _is_nontrivial_env_value(secret)}
    ordered = sorted(secrets, key=len, reverse=True)

    def clean(item: Any) -> Any:
        if isinstance(item, str):
            for secret in ordered:
                item = item.replace(secret, "***")
            return item
        if isinstance(item, dict):
            return {clean(key): clean(inner) for key, inner in item.items()}
        return [clean(inner) for inner in item] if isinstance(item, list) else item

    return clean(masked)


def check_masker(scripts_dir: Path | None) -> _Masker | None:
    """The credentials a client can read, short ones included. None if the file cannot be checked."""
    from ..privacy.judging import is_mixed  # which reads this module

    mask = _Masker([])
    if scripts_dir is None:
        return mask
    path = scripts_dir / ".env"
    try:
        path.lstat()
        raw = _read_bounded(str(path))
    except FileNotFoundError:
        return mask
    except (OSError, _Unscannable):
        return None
    if len(raw) > _MAX_FILE_BYTES:
        return None
    for text in readings(raw):
        pairs = saved_pairs(text)
        # saved_pairs leaves out short values.
        for line in statements(text):
            if pair := _parse_dotenv_line(line):
                raw_value = line.partition("=")[2].strip()
                pairs.append(pair)
                if raw_value.startswith("`"):
                    pairs.append((pair[0], raw_value[1:].partition("`")[0]))
                elif not raw_value.startswith(("'", '"')):
                    pairs.append((pair[0], raw_value.partition("#")[0].rstrip()))
        # A setting such as PAGE_SIZE=20 is also in the items.
        mask.values.update(value for name, value in pairs if len(value) >= 4 and (reads_as_credential(name) or is_mixed(value)))
        mask.values.update(secret for _, value in pairs if _is_url(value) and (secret := _url_secret(value)))
    return mask


def text_holds_secret(text: str, scripts_dir: Path) -> bool:
    """Whether a text shown outside the run holds a credential, one of ``scripts_dir/.env`` or a literal of its own."""
    env_secrets = _load_env_secrets(scripts_dir)
    return any(_scan_lines(Path("text"), text.splitlines(), env_secrets, _Masker(env_secrets)))


def format_findings(findings: list[SecretFinding]) -> str:
    """Format scan findings into a concise error message without leaking secret values."""
    first = findings[0]
    if first.line == 0:
        message = f"could not scan {first.path} for hardcoded secrets ({first.reason})"
    else:
        message = f"possible hardcoded secret in {first.path}:{first.line} ({first.reason})"
    extra = len(findings) - 1
    if extra > 0:
        message += f" (+{extra} more)"
    return message
