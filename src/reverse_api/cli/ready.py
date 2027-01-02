"""Before a run: the agent is chosen, and the package it needs is installed."""

from __future__ import annotations

import contextlib
import importlib
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

import click

from ..system.installation import ByHand, adding, by_hand, outdated, shown

if TYPE_CHECKING:
    from ..engines.registry import Sdk

_STARTED_OVER = "RAE_STARTED_OVER"
_THERE = "import importlib.util, sys; sys.exit(getattr(importlib.util.find_spec(sys.argv[1]), 'origin', None) is None)"


def make_ready(*, ask: bool, install: bool = True) -> None:
    """Installs what the chosen agent misses. With ``ask``, someone is there to choose one and to agree.

    Without, only Claude is installed, whose runs go on wherever it was in use. Any other run says itself what it misses,
    and so does a dry run, which does not ``install``.
    """
    from ..engines.registry import SDKS
    from ..runs import context

    config = context.config_manager
    if "sdk" not in config.in_file:
        if _ran_on_claude():
            config.config["sdk"] = "claude"
        elif ask and install:
            return _choose()  # even with Claude's package there: an older rae came with it
    name = config.get("sdk")
    sdk = SDKS.get(name) if isinstance(name, str) else None
    if not install or (name and sdk is None):
        return
    if sdk is not None and sdk.installed:
        if sdk.name == "claude" and outdated(sdk.name, str(sdk.package)):
            _install(sdk)  # the run goes on with the old one when that fails
        return
    if not ask:
        if sdk is not None and sdk.name == "claude":
            _install(sdk)
        return
    with contextlib.suppress(KeyboardInterrupt):
        if sdk is not None and (sdk.name == "claude" or _by_hand(sdk) or _agreed(sdk)) and _install(sdk):
            return
    _choose()


def _ran_on_claude() -> bool:
    from ..runs import context
    from ..runs.session import run_sdk

    # A session without an SDK dates from when Claude was the only one.
    return any((run_sdk(run) or (run.get("sdk_session") and "claude")) == "claude" for run in context.session_manager.history)


def _choose() -> None:
    from ..runs import context

    while True:
        sdk = _pick()
        if not sdk.installed and (todo := _by_hand(sdk)):
            context.config_manager.set("sdk", sdk.name)
            click.echo(f"{sdk.name} needs {sdk.package}, {sdk.brings}. {todo[0].upper()}{todo[1:]}", err=True)
            sys.exit(1)
        if sdk.installed or _agreed(sdk):
            context.config_manager.set("sdk", sdk.name)
            with contextlib.suppress(KeyboardInterrupt):
                if sdk.installed or _install(sdk):
                    return


def _pick() -> Sdk:
    import questionary

    from ..engines.registry import SDKS

    width = max(map(len, SDKS))
    choices = []
    for sdk in SDKS.values():
        notes = [sdk.label, *(["not installed yet"] if not sdk.installed else []), *(["for captures you make yourself"] if sdk.agent is None else [])]
        choices.append(questionary.Choice(title=f"{sdk.name:<{width}}  {' · '.join(notes)}", value=sdk.name))
    answer = questionary.select("Which agent should rae work with?", choices, instruction="(/settings changes it later)", qmark="").ask()
    if answer is None:
        _leave()
    return SDKS[answer]


def _agreed(sdk: Sdk) -> bool:
    import questionary

    answer = questionary.confirm(f"{sdk.name} needs {sdk.package}, {sdk.brings}. Install it now?", qmark="").ask()
    if answer is None:
        _leave()
    return bool(answer)


def _leave() -> NoReturn:
    sys.exit(130)


def _by_hand(sdk: Sdk) -> str | None:
    return by_hand(sdk.name, str(sdk.package))


def _install(sdk: Sdk) -> bool:
    """Installs the agent's package, then starts this command over with it. False when it could not.

    Only stderr is written to: a script reads stdout.
    """
    from ..system.processes import held_lock

    old = sdk.installed
    click.echo(f"{sdk.name} needs " + (f"a newer {sdk.package}" if old else f"{sdk.package}, which is not installed"), err=True)
    if os.environ.pop(_STARTED_OVER, None) == sdk.name:
        click.echo("error: its installation did not change that", err=True)
        return False
    # Scripts started together after an update all find it missing: one installs it for the others.
    with held_lock(Path(sys.prefix) / ".rae-install.lock", wait=900):
        importlib.invalidate_caches()
        if not sdk.installed or (old and outdated(sdk.name, str(sdk.package))):
            try:
                _add(sdk)
            except ByHand as e:
                click.echo(f"error: {e}", err=True)
                return False
            except OSError as e:
                click.echo(f"error: the installation did not start: {e}", err=True)
                return False
        _start_over(sdk.name)
    return True


def _add(sdk: Sdk) -> None:
    command = adding(sdk.name, str(sdk.package))
    click.echo(f"$ {shown(command)}", err=True)
    code = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=2).returncode
    if code or subprocess.run([sys.executable, "-P", "-c", _THERE, sdk.module], stdin=subprocess.DEVNULL, capture_output=True).returncode:
        raise ByHand(f"{sdk.package} is not installed: {shown(command[:1])} exited with code {code}")


def _start_over(name: str) -> None:
    """The installer may have changed files of rae itself: none of them is mixed with those already loaded."""
    os.environ[_STARTED_OVER] = name
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])
