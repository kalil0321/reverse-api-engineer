"""What a command settles before its run: isolation, effort, the session or a plain terminal."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NoReturn

import click

if TYPE_CHECKING:
    from ..isolation import policy as isolation


def break_as_ctrl_c() -> None:
    """On Windows, Ctrl-Break, the only one that reaches a run of `batch`, stops a run as Ctrl-C does."""
    if sys.platform == "win32":
        import signal

        signal.signal(signal.SIGBREAK, lambda *_: signal.raise_signal(signal.SIGINT))


def set_process_title() -> None:
    import setproctitle

    setproctitle.setproctitle("reverse-api-engineer")
    setproctitle.setthreadtitle("reverse-api-engineer")


def isolation_policy(flag: bool) -> isolation.Policy | isolation.IsolationError | None:
    """The isolation policy when it is on, or why it cannot be known; None for an ordinary run."""
    from ..isolation import policy as isolation

    try:
        policy = isolation.current(flag)
    except isolation.IsolationError as e:
        return e
    return policy if policy.enabled else None


def swallowed(*values: str | None) -> bool:
    """Whether an option took ``--isolated`` as its value, as `-u --isolated` does: the run is treated as isolated."""
    return any(value == "--isolated" for value in values)


def emit_dry_run(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()
    sys.exit(0 if payload["status"] == "ok" else 1)


def refuse_isolated(
    kind: str,
    policy: isolation.Policy | isolation.IsolationError,
    *,
    as_json: bool,
    json_stream: bool,
    build: Callable[[BaseException], dict[str, Any]],
) -> None:
    """Stops an isolated run that the policy refuses, before any browser, model or history entry. ``build`` makes its
    JSON payload, which echoes neither its prompt nor its URL."""
    from ..isolation import policy as isolation

    try:
        if isinstance(policy, isolation.IsolationError):
            raise policy
        isolation.require(kind)
    except isolation.IsolationError as e:
        if as_json or json_stream:
            payload = build(e)
            click.echo(json.dumps({"event": "result", **payload} if json_stream else payload))
        else:
            click.echo(f"error: {e}", err=True)
        sys.exit(1)


def choose_effort(level: str | None, model: str | None, *, isolated: bool) -> str | None:
    """Sets the effort of this process's runs, or says why ``--effort level`` cannot apply."""
    from ..engines import effort
    from ..engines.models import default_model_for_configured_sdk
    from ..engines.registry import sdk_for
    from ..runs import context

    effort.forget()
    if level is None:
        return None
    if isolated:
        return "--effort does not work with an isolated run, whose local model has no effort setting"
    sdk = sdk_for(context.config_manager.get("sdk", "claude")).name
    refused = effort.refusal(sdk, model or default_model_for_configured_sdk(), level)
    if refused is None:
        effort.choose(sdk, level)
    return refused


def choose_sandbox(on: bool, *, isolated: bool) -> str | None:
    """Holds this process's runs in a sandbox, or says why ``--sandbox`` cannot apply."""
    from ..engines import sandbox

    sandbox.choose(on and not isolated)
    return "--sandbox does not apply to an isolated run, which runs no command" if on and isolated else None


def choose_credentials(show: bool) -> None:
    """Whether the model of this process's runs sees the credentials of a site."""
    from ..privacy import run as privacy

    privacy.choose(show)


def end_as_misuse(message: str, *, as_json: bool, json_stream: bool, build: Callable[[str], dict[str, Any]]) -> NoReturn:
    if as_json or json_stream:
        payload = build(message)
        click.echo(json.dumps({"event": "result", **payload} if json_stream else payload))
    else:
        click.echo(f"error: {message}", err=True)
    sys.exit(2)


def in_session() -> bool:
    from ..repl.ledger import active

    return active() is not None


def in_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def open_session(
    mode: str = "agent",
    model: str | None = None,
    prompt: str | None = None,
    run: Callable[[], Any] | None = None,
    runner: Callable[..., Any] | None = None,
    target: str | None = None,
    max_cost: float | None = None,
) -> None:
    """The interactive CLI: the full-screen session, in ``mode``.

    A subcommand hands over ``run``, its ``prompt`` with every option bound, and ``runner(prompt, model)``,
    which starts later prompts in that mode with the options that still apply, such as --headless.
    In engineer mode, ``target`` is the run it works on, and the runner also takes it. ``max_cost`` holds for every
    run of the session, those reopened or started in another mode too.
    """
    from ..isolation import policy as isolation

    try:
        isolation.require("session")
    except isolation.IsolationError as e:
        click.echo(f"error: {e}", err=True)
        sys.exit(1)
    set_process_title()
    from ..repl.entry import run_session

    run_session(mode=mode, model=model, first=(prompt, run) if prompt and run else None, runner=runner, target=target, max_cost=max_cost)
