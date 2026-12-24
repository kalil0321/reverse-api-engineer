"""How the session shows code: its language, and where it really starts."""

from __future__ import annotations

import re
from pathlib import Path

LANGUAGES = {
    ".py": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".ts": "typescript",
    ".go": "go",
    ".java": "java",
    ".cs": "csharp",
    ".php": "php",
    ".rb": "ruby",
    ".c": "c",
    ".h": "c",
    ".psm1": "powershell",
    ".ps1": "powershell",
    ".md": "markdown",
    ".json": "json",
    ".sh": "bash",
}


LANGUAGE_NAMES = {"csharp": "c#", "javascript": "javascript", "typescript": "typescript", "powershell": "powershell"}


def language_for(path: str | Path) -> str:
    return LANGUAGES.get(Path(str(path)).suffix.lower(), "text")


def first_definition(source: str) -> int:
    """1-based line of the first function or class, where code says the most."""
    pattern = (
        r"\s*(async\s+def|def|class|function|func|export\s+(default\s+)?(async\s+)?function|export\s+class"
        r"|public\s+(static\s+)?(class|async|function))\b"
    )
    for n, line in enumerate(source.splitlines(), 1):
        if re.match(pattern, line):
            return n
    skip = ("import ", "from ", "require(", "using ", "#include", "package ", "//", "#", "<?php")
    lines = source.splitlines()
    i = 0
    if lines and lines[0].lstrip().startswith(('"""', "'''")):
        quote = lines[0].lstrip()[:3]
        i = 1 if lines[0].count(quote) >= 2 else next((n + 1 for n in range(1, len(lines)) if quote in lines[n]), 0)
    while i < len(lines) and (not lines[i].strip() or lines[i].lstrip().startswith(skip)):
        i += 1
    return i + 1 if i < len(lines) else 1
