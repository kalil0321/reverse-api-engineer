"""The words and file kinds that tell a credential from other text."""

from __future__ import annotations

EXCLUDED_FILENAMES = frozenset({".env", ".gitignore"})

EXCLUDED_DIRS = frozenset({"__pycache__", "node_modules", ".venv", "venv", ".git", "dist", "build", "target"})


BINARY_EXTENSIONS = frozenset(
    {
        ".pyc",
        ".pyo",
        ".so",
        ".dll",
        ".dylib",
        ".exe",
        ".o",
        ".a",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".woff",
        ".woff2",
    }
)


# A name reads as a credential when its last part is one of these: ACME_API_KEY, x-api-key, sessionId, APIKEY.
CREDENTIAL_WORDS = frozenset(
    {
        "key",
        "token",
        "secret",
        "password",
        "passwd",
        "passphrase",
        "pass",
        "pwd",
        "cookie",
        "session",
        "sessionid",
        "sessid",
        "sid",
        "auth",
        "authorization",
        "bearer",
        "signature",
        "sig",
        "credential",
        "csrf",
        "xsrf",
        "jwt",
        "apikey",
        "secretkey",
        "privatekey",
        "accesskey",
    }
)


# Or ends with one of these, too long to end another word by chance: csrftoken, PHPSESSID, clientsecret.
CREDENTIAL_TAILS = (
    "token",
    "secret",
    "password",
    "passwd",
    "cookie",
    "sessionid",
    "sessid",
    "signature",
    "credential",
    "authorization",
    "apikey",
    "secretkey",
    "privatekey",
    "accesskey",
)


# Cookies that anti-bot services set, captured as credentials: cf_clearance, __cf_bm, datadome, _abck.
CAPTURED_COOKIE_NAMES = ("cfclearance", "cfbm", "datadome", "abck", "bmsz", "akbmsc", "pxhd", "pxvid", "incapses", "visidincap", "reese84")

# Reserved for documentation: a URL on one of these is an example.
DOCUMENTATION_HOSTS = ("example.com", "example.net", "example.org")

TRIVIAL_ENV_VALUES = frozenset({"true", "false", "null", "none"})

# Whole words only, so a real value that happens to contain one, such as api.todoist.com, is still checked.
PLACEHOLDER_WORDS = frozenset({"your", "placeholder", "changeme", "replaceme", "redacted", "dummy", "fake", "sample", "example"})
