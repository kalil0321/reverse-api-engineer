"""`update`: installs the newest rae with the tool that installed this one: uv, pipx or pip."""

from __future__ import annotations

import importlib
import importlib.util
import re
import shlex
import subprocess
import sys
from collections import defaultdict
from importlib import metadata
from pathlib import Path
from typing import NoReturn

import click

from .. import __version__
from ..inputs import WITHOUT_CLAUDE
from ..repl.updates import PACKAGE, latest_version, version_key
from ..system.node import trusted_which

CLAUDE_SDK = "claude-agent-sdk"


class ByHand(Exception):
    """rae cannot replace itself here; the message says what to do instead."""


def update() -> None:
    try:
        latest = latest_version(timeout=10.0)
    except Exception as e:
        _fail(f"PyPI did not say which version is the latest: {e}")
    if version_key(latest) <= version_key(__version__):
        click.echo(f"rae {__version__} is up to date")
        return
    click.echo(f"update available: {__version__} → {latest}")
    try:
        command = installer()
    except ByHand as e:
        _fail(str(e))
    shown = shlex.join([Path(command[0]).name, *command[1:]])
    click.echo(f"$ {shown}")
    try:
        code = subprocess.run(command).returncode
    except OSError as e:
        _fail(f"the update did not start: {e}")
    importlib.invalidate_caches()
    installed = _version(PACKAGE)
    if code or installed is None:
        _fail(f"the update failed: {Path(command[0]).name} exited with code {code}")
    if version_key(installed) <= version_key(__version__):
        _fail(
            f"rae is still {installed}. It may have been installed with a fixed version, "
            "or its installer may be set to hold new releases back."
        )
    click.echo(f"rae is now {installed}. A session that is already open keeps {__version__} until you reopen it.")


def installer() -> list[str]:
    """The command that updates this rae where it is."""
    distribution = metadata.distribution(PACKAGE) if _version(PACKAGE) else None
    if distribution is None or distribution.read_text("direct_url.json"):
        raise ByHand("this rae was installed from a folder, a file or a repository, not from PyPI: update it there")
    prefix = Path(sys.prefix)
    receipt = prefix / "uv-receipt.toml"
    # uv keeps out what its receipt leaves out. Any other update installs every dependency again.
    if _version(CLAUDE_SDK) is None and not (receipt.is_file() and CLAUDE_SDK in receipt.read_text(encoding="utf-8")):
        raise ByHand(f"{CLAUDE_SDK} is not installed here, and the update would install it: see {WITHOUT_CLAUDE}")
    if receipt.is_file():
        # Reinstalling the package also makes uv ask PyPI again: its cache can miss a release for ten minutes.
        command = ["uv", "tool", "upgrade", PACKAGE, "--reinstall-package", PACKAGE]
    elif (prefix / "pipx_metadata.json").is_file():
        command = ["pipx", "upgrade", prefix.name]
    elif prefix.parent.name.startswith(("archive-v", "environments-v")):
        raise ByHand(f"uvx started this rae without installing it: run `uvx {PACKAGE}@latest`")
    elif (distribution.read_text("INSTALLER") or "").strip() == "pip" and importlib.util.find_spec("pip"):
        command = [sys.executable, "-P", "-m", "pip", "install", "--upgrade", _with_extras()]
    else:
        by_uv = shlex.join(["uv", "pip", "install", "--python", sys.executable, "--upgrade", _with_extras()])
        raise ByHand(f"update it with the tool that manages {prefix}, for example `{by_uv}`")
    if sys.platform == "win32":
        raise ByHand(f"Windows does not let a running program be replaced: run `{subprocess.list2cmdline(command)}`")
    found = command[0] if command[0] == sys.executable else trusted_which(command[0])
    if found is None:
        raise ByHand(f"{command[0]} installed this rae but is not on your PATH: run `{shlex.join(command)}` once it is")
    return [found, *command[1:]]


def _with_extras() -> str:
    """The package with the extras in use: pip leaves the packages of an extra behind when it is not named."""
    extras: dict[str, list[str]] = defaultdict(list)
    for requirement in metadata.requires(PACKAGE) or []:
        if found := re.match(r"([\w.-]+).*;.*\bextra == ['\"]([\w-]+)['\"]", requirement):
            extras[found[2]].append(found[1])
    used = sorted(extra for extra, names in extras.items() if all(_version(name) for name in names))
    return f"{PACKAGE}[{','.join(used)}]" if used else PACKAGE


def _version(name: str) -> str | None:
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None


def _fail(message: str) -> NoReturn:
    click.echo(f"error: {message}", err=True)
    sys.exit(1)
