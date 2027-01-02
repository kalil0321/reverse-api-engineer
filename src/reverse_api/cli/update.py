"""`update`: installs the newest rae with the tool that installed this one: uv, pipx or pip."""

from __future__ import annotations

import importlib
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

import click

from .. import __version__
from ..repl.updates import latest_version, version_key
from ..system.installation import PACKAGE, ByHand, shown, updating, version_of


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
        command = updating()
    except ByHand as e:
        _fail(str(e))
    click.echo(f"$ {shown(command)}")
    try:
        code = subprocess.run(command).returncode
    except OSError as e:
        _fail(f"the update did not start: {e}")
    importlib.invalidate_caches()
    installed = version_of(PACKAGE)
    if code or installed is None:
        _fail(f"the update failed: {Path(command[0]).name} exited with code {code}")
    if version_key(installed) <= version_key(__version__):
        _fail(
            f"rae is still {installed}. It may have been installed with a fixed version, "
            "or its installer may be set to hold new releases back."
        )
    click.echo(f"rae is now {installed}. A session that is already open keeps {__version__} until you reopen it.")


def _fail(message: str) -> NoReturn:
    click.echo(f"error: {message}", err=True)
    sys.exit(1)
