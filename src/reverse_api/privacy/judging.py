"""Tells a credential from the rest, by the name it goes by and the way it is written."""

from __future__ import annotations

import re
from functools import lru_cache

from ..checks.secrets import _is_placeholder, reads_as_credential
from .vault import STAND_IN_RE

_PASSWORD_RE = re.compile(r"(?i)pass(?:word|wd|phrase|code)|^pwd$|^otp$|^pin$|^cvv$")
_COMMON_NAME_RE = re.compile(rf"{_PASSWORD_RE.pattern}|(?:^|[_-])(?:pass|pwd)$")
# How forms call it for short, and in other languages, where it may also be a key or a word.
_PASSWORD_NAME_RE = re.compile(
    rf"{_COMMON_NAME_RE.pattern}|(?:^|[_-]|user|login|txt)(?:pass|pwd|pw|psw|pswd|mdp|clave|senha|has[lł]o|heslo|passord|parola|[sş]ifre)$"
    r"|mot[_-]?de[_-]?passe|passwort|kennwort|contrase[nñ]a|wachtwoord|adgangskode|l[oö]senord|salasana|jelsz[oó]"
)
# Also a key, a word or a cipher in their languages.
_AMBIGUOUS_NAME_RE = re.compile(r"(?i)(?:clave|parola|has[lł]o|heslo|[sş]ifre)$")
# Where a list goes on, and what tells one record from another: the client needs to see how these work.
_PAGING_RE = re.compile(r"(?i)(?:next|prev|previous|page|paging|continuation|cursor|scroll|sync|resume|after|before)[_-]?\w{0,16}(?:token|key)$")
# What a file, a record or a style is filed under.
_FILED_RE = re.compile(
    r"(?i)(?:css|cache|sort|object|s3|file|image|photo|video|media|asset|storage|route|url|query|partition|row|group|item|index|component|module"
    r"|listing|product|record|entity)[_-]?key$"
)
_PLAIN_KEYS = frozenset({"key", "keys", "pass", "sig", "signature", "translationkey", "i18nkey", "primarykey"})
# Names that say little alone, but hold what signs a user in when an address or a form carries them.
_SIGN_IN_PARAMETERS = frozenset({"code", "state", "ticket", "assertion", "code_verifier", "samlresponse", "samlrequest", "samlart"})
_SIGNING_PARAMETERS = frozenset({"key", "sig", "signature"})
_NOT_PASSWORDS = frozenset({"true", "false", "null", "none", "undefined", "password", "text", "off", "on", "required", "invalid"})
_LONGEST_MESSAGE = 200
# What a site says of a password in the field that bears its name: a mistake in a form, a label. Whole sentences only,
# for a password made of words may hold some of these: "you must be kidding".
_SAID_OF_ONE_RE = re.compile(
    r"(?i)\b(?:must|should|may|cannot|can't|can not|doit|doivent)\s(?:\w+\s)?(?:be|have|contain|include|exceed|contenir|avoir|comporter|être|faire)\b"
    r".*\b(?:least|most|char\w*|digits?|letters?|numbers?|symbols?|same|different|between|longer|shorter|strings?|valid|provided|specified|empty|blank|null"
    r"|caract\w*|chiffres?|lettres?|majuscules?|vide)\b"
    r"|\b(?:is|are|est)\s(?:required|invalid|incorrect|wrong|missing|blank|empty|not valid|not correct|requis|obligatoire|invalide|incorrecte?)[.!]?$"
    r"|(?:^|\b(?:is|est)\s)(?:too|trop)\s(?:short|long|weak|common|courte?|longue?|faible)(?:\s\([^()]*\))?[.!]?$"
    r"|\b(?:do not|does not|don't|doesn't)\smatch[.!]?$|^(?:at least|minimum(?: of)?|au moins)\s\d+\s(?:char|letter|digit|caract)\w*[.!]?$"
    r"|^(?:(?:please|the|your|a|new|current|old|enter|choose|create|confirm|repeat|forgot|reset|change|show|hide|wrong|invalid|incorrect"
    r"|le|votre|un|nouveau|ancien|saisissez|entrez|choisissez|confirmez)\s){0,4}"
    r"(?:password|passcode|passphrase|mot de passe)(?:\s(?:again|oublié|actuel))?\s?[.?!:*…]{0,3}$"
)
# "The password is SHA256" says how it is kept.
_ALGORITHM_RE = re.compile(r"(?i)(?:sha|md|aes|rsa|base|utf|ascii|argon|bcrypt|scrypt|pbkdf)[-_]?\d")

# What is said of a credential, and not one: passwordHint, token_type.
_ABOUT_RE = re.compile(
    r"(?i)(?:type|name|label|hint|help|title|text|message|error|placeholder|field|selector|input|policy|rules?|pattern|regex|format|strength"
    r"|length|(?<!ad)min|max|count|required|enabled|visible|updated|changed|reset|at|date|age|expir\w{0,8}|url|uri|link|path|page|id)$"
)
_SETTING_RE = re.compile(
    r"(?i)[_-](?:key|endpoint|route|css|class|xpath|file|env|var|store|prefix|param|query|header|selector|subject|template|sender|deadline|expiry"
    r"|expires[_-]in|ms|seconds|minutes|hours|days|timeout|ttl|interval|window|duration|period|cooldown|lifetime|delay|grace|cost|factor|rounds|iterations|attempts|retries|limit)$"
)
_ENDS_AS_PASSWORD_RE = re.compile(r"(?i)(?:pass(?:word|wd|phrase|code)?|pwd|pin|otp|cvv|code|token|secret)$")
_ROUTE_RE = re.compile(r"/[A-Za-z_./-]*")  # /River42 is a password
_BLANK_RE = re.compile(r"(?i)\b(?:pass\w*|pwd|token|secret|key|value|credentials?)\b")
_ITS_WORDS_RE = re.compile(
    r"(?i)pass|pwd|token|secret|\b(?:your|enter|must\b|required|invalid|forgot|field|input|user|string|number|or\b"
    r"|at least|minimum|digits?\b|letters|character)"
)
# A variable, a type, a dotted name, a label of one word. Two of them with a digit are still no password.
_IDENTIFIER_RE = re.compile(r"[A-Za-z_$][\w$]*(?:(?:[.:/-]|::|->)[A-Za-z_$][\w$]*)*[!?:*]?")
# A template, a call, a selector, a pattern.
_CODE_RE = re.compile(
    r"^[$%^<]|[$#{]\{|\w\(.*\)|\(\?|^\{.*\}$|\[[\w-]+[*^$~|]?=.*\]|\w\[[\w-]*\]|^\[[\w -]+\]$"
    r"|^[#.][A-Za-z][\w-]*(?:[\s.#>:].*)?$|=>|%s|^(?:process|import\.meta)\.env\b|^(?:input|textarea|form)[#.][A-Za-z]|^(?:min|max)_?length\b"
)
# [Lake] View 59, and neither a list nor [object Object].
_BRACKETED_RE = re.compile(r"\[[A-Za-z]\w*\][^\[\],]*[^\s\[\],]$")
_WORDS_AND_NUMBERS_RE = re.compile(r"[A-Za-z]+(?:[-_.:/]?\d{1,4})?(?:[-_.:/](?:[A-Za-z]+\d{0,2}|\d{1,4}))*")

# A digit beside a letter, or a capital after a small letter: words have few of these, generated values many.
_CHANGE_RE = re.compile(r"[a-z](?=[A-Z0-9])|[A-Z](?=[0-9])|[0-9](?=[A-Za-z])")
_WORDS_RE = re.compile(r"[A-Z]?[a-z]{2,}")
_CODE_CHARACTERS = frozenset("{}$()[]<>`|\\")
_DATE_RE = re.compile(r"\d{4}-\d\d-\d\d(?:$|[T ])")
_FILE_RE = re.compile(r"\.(?:js|mjs|ts|css|py|json|html?|png|jpe?g|svg|webp|gif|woff2?|har|txt|md)$", re.I)


@lru_cache(maxsize=65_536)
def names_a_credential(name: str) -> bool:
    if _PASSWORD_RE.search(name):
        return True
    if re.sub(r"[_.-]", "", name.lower()) in _PLAIN_KEYS or _PAGING_RE.search(name) or _FILED_RE.search(name):
        return False
    return reads_as_credential(name)


def is_generated(value: str) -> bool:
    """Whether a value was drawn at random, unlike a word, a name of the code, a date or a path."""
    size = len(value)
    if size < 16 or value[0] == "/" or STAND_IN_RE.search(value) or _FILE_RE.search(value):
        return False
    if value.isdigit():
        return size >= 20
    changes, digits = len(_CHANGE_RE.findall(value)), sum(c.isdigit() for c in value)
    if digits <= 3 and len(_WORDS_RE.sub("", value)) <= size * 0.2:  # getTokenFromPage2
        return False
    if digits >= size / 2:  # a hexadecimal token may have few letters
        return changes >= 4
    return changes >= 4 and changes >= size * (0.15 if digits else 0.3)


def is_literal(value: str) -> bool:
    """Whether a value beside a credential's own header is one, and not the code or the words that stand for it."""
    if len(value) < 6 or any(c.isspace() or c in _CODE_CHARACTERS for c in value) or STAND_IN_RE.search(value) or _is_placeholder(value):
        return False
    return sum(c.isdigit() for c in value) >= 2 or is_generated(value)


def holds_value(name: str, value: str, *, decoded: bool = False) -> bool:
    """Whether a field named like a credential holds one, and not a word, a number of seconds or a sentence."""
    if STAND_IN_RE.search(value) or (not decoded and value[:1] in ("{", "[") and not _BRACKETED_RE.match(value)):
        return False  # its own fields are looked at one by one
    if _PASSWORD_RE.search(name):
        return value.lower() not in _NOT_PASSWORDS and not (len(value) <= _LONGEST_MESSAGE and _SAID_OF_ONE_RE.search(value))
    if len(value) < 6 or any(c.isspace() for c in value) or value.lower().startswith(("http://", "https://", "/", "${")):
        return False
    return len(value) >= 16 or any(c.isdigit() for c in value) or not (value.islower() or value.istitle() or value.isupper())


def is_written_out(name: str, value: str) -> bool:
    """Whether a quoted field in what a command prints holds a credential, and not what a program, a schema or a form says of it."""
    if not holds_value(name, value, decoded=True) or _ABOUT_RE.search(name):
        return False
    if _is_placeholder(value) or _CODE_RE.search(value) or _DATE_RE.match(value):
        return False
    if not _PASSWORD_RE.search(name):
        return is_literal(value) and not _WORDS_AND_NUMBERS_RE.fullmatch(value)
    if len(value) < 4 or value.startswith(("http://", "https://", "/")):
        return False
    if any(c.isspace() for c in value):  # a passphrase, and not a sentence or a label
        if _ITS_WORDS_RE.search(value) or "|" in value:
            return False
        titled = value.istitle() and len(value.split()) >= 4
        return titled or any(c.isdigit() for c in value) or not (value[:1].isupper() or value[-1] in ".?!:…")
    if _IDENTIFIER_RE.fullmatch(value):
        return any(c.isdigit() for c in value) and not _ITS_WORDS_RE.search(value)
    return True


def names_a_password(name: str) -> bool:
    """Whether a password goes by this name, and not what is said of one."""
    return _PASSWORD_NAME_RE.search(in_words(name)) is not None and not (_ABOUT_RE.search(name) or _SETTING_RE.search(name))


def commonly_names_a_password(name: str) -> bool:
    """Whether the name alone tells it, with nothing of a sign-in beside it."""
    return _COMMON_NAME_RE.search(name) is not None


def may_name_a_key(name: str) -> bool:
    """Whether the name of a password is as often that of something else: ``clave`` is a key too."""
    return _AMBIGUOUS_NAME_RE.search(name) is not None


def last_name(name: str) -> str:
    """``password`` for ``user[password]`` or ``user.password``."""
    return re.split(r"[\[.$]", name.rstrip("]"))[-1]


def is_blank(value: str) -> bool:
    """Whether a line of a ``.env`` is still to fill in. ``Mind Your Step 42!`` is a password."""
    value = re.sub(r"(?<=\w)\.{3}(?=\w)", "", value)  # sk-... is to fill in, Red...7! is not
    words = any(c.isspace() for c in value) and value[0] != "<"
    return _is_placeholder(value) and (not words or _BLANK_RE.search(value) is not None)


def in_words(name: str) -> str:
    """``site_Pass`` for ``sitePass2``: the number is that of a second account. ``PassWord`` stays one word."""
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])(?!(?<=[Pp]ass)(?:Word|Wd|Phrase|Code))", "_", re.sub(r"[_-]?\d+$", "", name))


def is_saved_password(name: str, value: str) -> bool:
    """Whether a line of a ``.env`` holds a password, and not a route or a duration named after one."""
    name = in_words(name)
    about = _SETTING_RE.search(name) or _ABOUT_RE.fullmatch(re.split("[_-]", name)[-1])  # ACCOUNT does not end with "count"
    if not _PASSWORD_NAME_RE.search(name) or about or is_blank(value):
        return False
    return _ENDS_AS_PASSWORD_RE.search(name) is not None or not _ROUTE_RE.fullmatch(value)


def is_saved_credential(name: str, value: str) -> bool:
    """Whether a line of a ``.env`` holds a credential, and not a setting."""
    if is_blank(value):
        return False
    if _PASSWORD_NAME_RE.search(in_words(name)):  # PASSWORD_RESET_API_KEY
        return is_saved_password(name, value) or is_mixed(value)
    return names_a_credential(name) and holds_value(name, value)


def is_mixed(value: str) -> bool:
    """Whether one word has letters and digits as a key has, and not as ``user_password2``."""
    if len(value) < 8 or value[0] == "#" or any(c.isspace() or c in "/{}()<>" for c in value):
        return False
    return any(c.isdigit() for c in value) and any(c.isalpha() for c in value) and _WORDS_AND_NUMBERS_RE.fullmatch(value) is None


def is_told(value: str, *, spoken: bool) -> bool:
    """Whether what follows "password:" in a text is one. ``spoken`` after "password is", where no code stands."""
    if STAND_IN_RE.search(value) or _is_placeholder(value) or _CODE_RE.search(value) or _ALGORITHM_RE.match(value):
        return False
    return is_mixed(value) or (spoken and sum(c.isdigit() for c in value) >= 2 and any(c.isalpha() for c in value))


def is_code(name: str, value: str) -> bool:
    """Whether a number is a password or a one-time code, by its name."""
    return bool(_PASSWORD_RE.search(name)) and 4 <= len(value) <= 64


def signs_in(name: str, value: str) -> bool:
    """Whether a parameter of an address or a form is a credential though its name is a common one."""
    low = name.lower()
    return low in _SIGN_IN_PARAMETERS | _SIGNING_PARAMETERS and is_generated(value)
