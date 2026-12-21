"""Post-generation scan for hardcoded credentials in generated client outputs."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

_EXCLUDED_FILENAMES = frozenset({".env", ".gitignore"})
_EXCLUDED_DIRS = frozenset({"__pycache__", "node_modules", ".venv", ".git", "dist", "build", "target"})
_BINARY_EXTENSIONS = frozenset(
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
_MAX_FILE_BYTES = 2 * 1024 * 1024
_MIN_ENV_VALUE_LEN = 8
_TRIVIAL_ENV_VALUES = frozenset({"true", "false", "null", "none"})
_PLACEHOLDER_MARKERS = (
    "your_",
    "your-",
    "placeholder",
    "example",
    "changeme",
    "replace_me",
    "replace-me",
    "todo",
    "<your",
    "dummy",
    "fake_",
    "sample",
    "redacted",
)
# Every quantifier is bounded and every token pattern starts at a token boundary, so a line scans in linear time.
_MAX_TOKEN = 8192
_ALL_CAPS_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,4096}$")
_INTERPOLATION_RE = re.compile(r"\{[A-Za-z0-9_.:-]{0,128}\}|\$[A-Za-z_{(]|#\{|%(?:[sdvq]|\(\w{1,64}\)[sdvq])")
_SECRET_QUERY_PARAMS = frozenset(
    {"token", "key", "secret", "sig", "signature", "auth", "password", "access_token", "api_key"}
)
_BARE_PATH_RE = re.compile(r"^/[A-Za-z0-9._~:/-]{0,4096}$")
_MIME_TYPE_RE = re.compile(r"^(?:application|text|image|audio|video|multipart)/[A-Za-z0-9.+-]{1,128}$")

_JWT_RE = re.compile(
    rf"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{{10,{_MAX_TOKEN}}}\.eyJ[A-Za-z0-9_-]{{10,{_MAX_TOKEN}}}\.[A-Za-z0-9_-]{{10,{_MAX_TOKEN}}}"
)
_BEARER_RE = re.compile(rf"\bBearer\s{{1,16}}([A-Za-z0-9._~+/=-]{{16,{_MAX_TOKEN}}})", re.IGNORECASE)
_PREFIX_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,1024}\b")),
    ("GitHub token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,1024}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,1024}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,1024}\b")),
    ("API key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,1024}\b")),
)
_SECRET_ASSIGN_RE = re.compile(
    r"""(?i)\b(?:api_?key|access_?token|refresh_?token|auth_?token|session_?token|session_?id|"""
    r"""session_?cookie|client_?secret|password|authorization|cookie|secret_?key|private_?key)"""
    r"""["']?\s{0,16}[:=]\s{0,16}(['"])([^'"\n]{20,4096})\1"""
)


@dataclass(frozen=True)
class SecretFinding:
    """A single suspected hardcoded credential (value is never stored)."""

    path: Path
    line: int
    reason: str


def _is_placeholder(value: str) -> bool:
    low = value.lower().strip()
    if any(marker in low for marker in _PLACEHOLDER_MARKERS):
        return True
    if "xxx" in low and len(set(low)) <= 4:
        return True
    if value.startswith("<") and value.endswith(">"):
        return True
    if value.startswith("${") and value.endswith("}"):
        return True
    return False


def _is_credential_free_url(value: str) -> bool:
    low = value.lower()
    if not low.startswith(("http://", "https://")):
        return False
    parts = urlsplit(value)
    if parts.username or parts.password:
        return False
    for param, _ in parse_qsl(parts.query, keep_blank_values=True):
        param_low = param.lower()
        if param_low in _SECRET_QUERY_PARAMS or any(secret_key in param_low for secret_key in _SECRET_QUERY_PARAMS):
            return False
    return True


def _is_interpolated(value: str) -> bool:
    return bool(_INTERPOLATION_RE.search(value))


def _is_nontrivial_env_value(value: str) -> bool:
    if len(value) < _MIN_ENV_VALUE_LEN:
        return False
    if value.isdigit() or value.lower() in _TRIVIAL_ENV_VALUES:
        return False
    if _is_placeholder(value) or _is_credential_free_url(value):
        return False
    if _BARE_PATH_RE.match(value) or _MIME_TYPE_RE.match(value.lower()):
        return False
    return True


def _load_env_secrets(scripts_dir: Path) -> list[tuple[str, str]]:
    """Return ``(var_name, value)`` pairs from ``scripts_dir/.env`` worth scanning for."""
    env_file = scripts_dir / ".env"
    if not env_file.is_file():
        return []
    try:
        content = env_file.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []

    secrets: list[tuple[str, str]] = []
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        key = key.strip()
        value = raw_value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if key and _is_nontrivial_env_value(value):
            secrets.append((key, value))
    # Match longest values first so a more specific key name is reported.
    secrets.sort(key=lambda item: len(item[1]), reverse=True)
    return secrets


def _iter_scannable_files(scripts_dir: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(scripts_dir.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(scripts_dir).parts
        if any(part in _EXCLUDED_DIRS for part in rel_parts[:-1]):
            continue
        if path.name in _EXCLUDED_FILENAMES:
            continue
        if path.suffix.lower() in _BINARY_EXTENSIONS:
            continue
        try:
            if path.stat().st_size > _MAX_FILE_BYTES:
                continue
        except OSError:
            continue
        files.append(path)
    return files


def _read_text_lines(path: Path) -> list[str] | None:
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return text.splitlines()


def _match_line_pattern(line: str) -> str | None:
    """Return a high-confidence secret category name if the line embeds a literal secret."""
    if _JWT_RE.search(line):
        return "JWT token"
    bearer = _BEARER_RE.search(line)
    if bearer and not _is_placeholder(bearer.group(1)) and not _is_interpolated(bearer.group(1)):
        return "Bearer token"
    for label, pattern in _PREFIX_PATTERNS:
        if pattern.search(line):
            return label
    assign = _SECRET_ASSIGN_RE.search(line)
    if assign:
        value = assign.group(2).strip()
        if (
            not _is_placeholder(value)
            and not _is_interpolated(value)
            and not _is_credential_free_url(value)
            and not _ALL_CAPS_NAME_RE.match(value)
            and (" " not in value or "=" in value or ";" in value)
        ):
            return "hardcoded credential literal"
    return None


def scan_output_dir(script_path: str | Path) -> list[SecretFinding]:
    """Scan generated files alongside ``script_path`` for leaked secrets.

    ``.env`` and ``.gitignore`` are intentionally excluded because ``.env`` is
    where generated clients store live captured credentials. Any non-trivial
    value from ``.env`` appearing literally in another file (including
    ``.env.example``) is flagged, along with high-confidence secret literals.
    """
    target = Path(script_path)
    if target.is_dir():
        scripts_dir = target
    elif target.exists():
        scripts_dir = target.parent
    else:
        return []

    env_secrets = _load_env_secrets(scripts_dir)
    findings: list[SecretFinding] = []
    for path in _iter_scannable_files(scripts_dir):
        lines = _read_text_lines(path)
        if lines is None:
            continue
        for lineno, line in enumerate(lines, start=1):
            reason: str | None = None
            for key, value in env_secrets:
                if value in line:
                    reason = f"value from .env ({key})"
                    break
            if reason is None:
                reason = _match_line_pattern(line)
            if reason is not None:
                findings.append(SecretFinding(path=path, line=lineno, reason=reason))
    return findings


def format_findings(findings: list[SecretFinding]) -> str:
    """Format scan findings into a concise error message without leaking secret values."""
    first = findings[0]
    message = f"possible hardcoded secret in {first.path}:{first.line} ({first.reason})"
    extra = len(findings) - 1
    if extra > 0:
        message += f" (+{extra} more)"
    return message
