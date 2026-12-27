"""`rae agent` and manual capture: a browser session recorded for a run, by an agent or by the user, then engineered
into a client."""

from __future__ import annotations

import logging
import os
import sys
import time
import traceback
import uuid
from collections.abc import Callable
from concurrent.futures import CancelledError
from pathlib import Path
from typing import Any

import click
from rich.console import Console
from rich.markup import escape

from .. import inputs
from ..browser.address import normalize_url
from ..engines import sandbox
from ..engines.models import default_model_for_configured_sdk
from ..engines.registry import SDKS, budget_refusal, sdk_for
from ..isolation import policy as isolation
from ..output.payload import _missing_client_error
from ..paths import get_har_dir, is_run_id
from ..ui.terminal import ERROR_CTA
from . import context
from .clients import client_language
from .engineering import run_engineer
from .files import BATCH_RE, working
from .naming import generate_run_id, get_timestamp
from .records import (
    client_paths,
    default_output,
    keep_session_cost,
    output_for_run,
    resume_point,
    run_totals,
    session_recorder,
    session_sdk,
    wants_local_copy,
)

console = Console()

_ALLOW_CHROME = (
    "in your Chrome, open chrome://inspect/#remote-debugging, turn on remote debugging and start again, "
    "or pick rae for the manual mode browser in /settings"
)


def _manual_browser(session: Any) -> str:
    """``mine`` or ``rae``: the saved choice, else the user's answer in the session, saved in turn."""
    from ..repl.settings import MANUAL_BROWSERS

    saved = context.config_manager.get("manual_browser")
    if saved in dict(MANUAL_BROWSERS):
        return str(saved)
    if session is None:
        return "rae"
    question = "which browser should manual mode record? /settings changes it later"
    session.view.question(question)
    asked = session.ask_user({"question": question, "options": list(MANUAL_BROWSERS)})
    if not session.stops_with(asked.cancel):
        asked.cancel()
    try:
        answer = asked.result()
    finally:
        session.on_stop = None
    session.view.answer(answer or "skipped")
    if answer not in dict(MANUAL_BROWSERS):
        return "rae"  # for this time: the next capture asks again
    context.config_manager.set("manual_browser", answer)
    return str(answer)


def _require_browser(own_chrome: bool) -> None:
    """Refuses a capture whose browser cannot open."""
    from ..browser.chrome import check_chrome_connection
    from ..browser.launch import chrome_program

    if own_chrome:
        _, status = check_chrome_connection(context.config_manager.get)
        if not status.ok:
            raise click.ClickException(f"{status.reason}; {_ALLOW_CHROME}")
    elif chrome_program() is None:
        try:
            import playwright.sync_api  # noqa: F401
            import playwright_stealth  # noqa: F401
        except ImportError as exc:
            raise click.ClickException(
                "Manual mode found no Google Chrome. Install it, or use Playwright's browser:\n\n"
                "    pip install 'reverse-api-engineer[manual]'\n"
                "    playwright install chromium"
            ) from exc


def _refused_inputs(
    sdk: str | None, url: str | None, output_dir: str | None, *, writes: bool = True, resume: dict[str, Any] | None = None, **options: Any
) -> dict[str, Any] | None:
    config = context.config_manager
    refused = inputs.refusal(
        config, sdk, url=normalize_url(url) if url and not resume else None, output_dir=output_dir,
        language=config.get("output_language") if writes and not resume else None, resume=resume, **options,
    )  # fmt: skip
    if not refused and resume and not client_language(str(resume["run_id"]), output_dir):
        refused = inputs.language_refusal(config.get("output_language"))
    if refused:
        console.print(f" [red]error:[/red] {escape(refused['error'])}")
    return refused


def run_manual_capture(
    prompt: str | None = None,
    url: str | None = None,
    reverse_engineer: bool = True,
    model: str | None = None,
    output_dir: str | None = None,
    max_cost: float | None = None,
) -> dict[str, Any] | None:
    """Shared logic for manual capture; ``max_cost`` is for the engineering that follows."""
    isolation.require("manual")

    if not prompt:
        raise click.UsageError("a prompt is required")

    from ..browser.manual import ManualBrowser
    from ..repl.ledger import active

    sdk = context.config_manager.get("sdk", "claude")
    if reverse_engineer and (refused := budget_refusal(sdk, max_cost)):
        console.print(f" [red]error:[/red] {escape(refused['error'])}")
        return refused
    chosen = sdk_for(sdk).model_for_engineer(context.config_manager, model, None) if reverse_engineer else None
    if refused := _refused_inputs(sdk if reverse_engineer else None, url, output_dir, writes=reverse_engineer, model=chosen):
        return refused
    output_dir = output_dir or context.config_manager.get("output_dir")
    session = active()
    try:
        own_chrome = _manual_browser(session) == "mine"
    except CancelledError:
        return {"error": "interrupted", "kept": False}
    _require_browser(own_chrome)  # before a run is recorded, so none is left behind
    if session is not None and session.stopping:
        return {"error": "interrupted", "kept": False}

    run_id = generate_run_id()
    with working(run_id):
        timestamp = get_timestamp()
        browser = ManualBrowser(run_id=run_id, prompt=prompt, output_dir=output_dir, own_chrome=own_chrome)
        if session is not None and not session.stops_with(browser.stop):  # esc ends the browsing; the capture is kept
            return {"error": "interrupted", "kept": False}
        folder = get_har_dir(run_id, output_dir)
        started = False
        try:
            har_path = browser.start(start_url=url)
            started = True
        finally:
            if session is not None:
                session.on_stop = None
            # A browser that never launched writes no HAR and leaves no run; a capture that failed later keeps its run.
            if started or browser.har_path.exists():
                context.session_manager.add_run(
                    run_id=run_id,
                    prompt=prompt,
                    timestamp=timestamp,
                    url=url,
                    model=model,
                    mode="manual",  # Track mode in history
                    sdk=sdk,
                    paths={"har_dir": str(folder)},
                )

        if browser.stopped or (session is not None and session.stopping):
            # Stopped rather than finished, or stopped while it was being saved: the capture is saved, and /history can engineer it later.
            return {"run_id": run_id, "error": "interrupted"}

        if reverse_engineer:
            # run_engineer records the run; its result tells the session whether it was stopped.
            return run_engineer(run_id=run_id, har_path=har_path, prompt=prompt, model=model, output_dir=output_dir, max_cost=max_cost)
        console.print(" [dim]>[/dim] [white]recording complete[/white]")
        console.print(f" [dim]>[/dim] [white]run_id: {run_id}[/white]")
        console.print(f" [dim]>[/dim] [dim]use 'reverse-api-engineer engineer {run_id}' to engineer later[/dim]\n")
        return None


def run_agent_capture(
    prompt: str | None = None,
    url: str | None = None,
    model: str | None = None,
    output_dir: str | None = None,
    interactive: bool = True,
    headless: bool = False,
    json_event_sink: Callable[[dict[str, Any]], None] | None = None,
    max_cost: float | None = None,
    local_copy: bool = True,
) -> dict[str, Any] | None:
    """Shared logic for agent capture mode."""
    agent_provider = context.config_manager.get("agent_provider", "chrome-mcp")
    return run_auto_capture(
        prompt=prompt,
        url=url,
        model=model,
        output_dir=output_dir,
        agent_provider=agent_provider,
        interactive=interactive,
        headless=headless,
        json_event_sink=json_event_sink,
        max_cost=max_cost,
        local_copy=local_copy,
    )


def _session_browser_note(agent_provider: str, headless: bool, browser_url: str | None = None) -> str | None:
    """In the full-screen session, one line about the browser; setup steps only show up if connecting fails."""
    from ..repl.ledger import active

    if active() is None:
        return None
    if agent_provider == "chrome-mcp":
        if headless:
            return "the agent uses its own headless Chrome"
        if browser_url:
            return f"the agent drives the Chrome at {browser_url} · avoid sensitive sites while it runs"
        return "the agent drives your Chrome through auto-connect · accept Chrome's connection prompt · avoid sensitive sites while it runs"
    if agent_provider == "agent-browser":
        return "the agent drives a browser through the agent-browser CLI"
    return None


def _chrome_mcp_preflight() -> tuple[str | None, dict[str, Any] | None]:
    """Headed chrome-mcp: ``(browser_url, None)`` when Chrome is reachable, else the run's error result."""
    from ..browser.chrome import check_auto_connect, check_browser_url, chrome_browser_url, is_browser_url

    browser_url = chrome_browser_url(context.config_manager.get)
    if browser_url:
        connection = check_browser_url(browser_url)
        if connection.ok:
            return browser_url, None
        console.print()
        console.print(" [dim]chrome devtools mcp (browser url)[/dim]")
        if is_browser_url(browser_url):
            console.print(f" [dim]chrome_browser_url is {browser_url}: start that Chrome with remote debugging,[/dim]")
        console.print(" [dim]fix chrome_browser_url in ~/.reverse-api/config.json or RAE_CHROME_BROWSER_URL, or run with --headless[/dim]")
        console.print()
        console.print(f" [red]error:[/red] {connection.reason}")
        return browser_url, {"error": connection.message, "error_kind": "config_invalid", "error_reported": True}

    auto_connect = check_auto_connect()
    if auto_connect.ok:
        return None, None
    console.print()
    console.print(" [dim]chrome devtools mcp (auto-connect)[/dim]")
    console.print(" [dim]auto-connect setup:[/dim]")
    console.print(" [dim] 1. chrome 146+ required[/dim]")
    console.print(" [dim] 2. go to chrome://inspect/#remote-debugging[/dim]")
    console.print(' [dim] 3. click "Enable auto-connect" and keep chrome open[/dim]')
    console.print(" [dim] 4. node.js v20.19+[/dim]")
    console.print(" [dim]or run with --headless, or pick another provider in /settings[/dim]")
    console.print()
    console.print(f" [red]error:[/red] {auto_connect.reason}")
    return None, {"error": auto_connect.message, "error_kind": "config_invalid", "error_reported": True}


def run_auto_capture(
    prompt: str | None = None,
    url: str | None = None,
    model: str | None = None,
    output_dir: str | None = None,
    agent_provider: str = "chrome-mcp",
    interactive: bool = True,
    headless: bool = False,
    json_event_sink: Callable[[dict[str, Any]], None] | None = None,
    resume: dict[str, Any] | None = None,
    max_cost: float | None = None,
    local_copy: bool | None = None,
) -> dict[str, Any] | None:
    """Auto mode: LLM-driven browser automation + real-time reverse engineering.

    ``resume`` is a past run's history entry: the run reopens its SDK session instead of starting one.
    ``max_cost`` stops the run once it has spent that many USD; ``local_copy`` also leaves the client under ./scripts.
    """
    isolation.require("agent")
    if resume and not is_run_id(str(resume.get("run_id", ""))):
        return {"error": "RUN_ID is not a run id", "error_kind": "misuse"}
    given = output_dir
    output_dir = output_for_run(resume, given)
    if not prompt:
        raise click.UsageError("a prompt is required")

    # Read once: /settings may change the SDK while the browser is being prepared.
    sdk = session_sdk(resume) or context.config_manager.get("sdk", "claude")
    if refused := _refused_inputs(sdk, url, output_dir, browser=agent_provider, model=model, resume=resume, saved_folder=not given):
        return refused
    local_copy = wants_local_copy(resume, local_copy) and (not resume or default_output(output_dir))
    spec = sdk_for(sdk)
    if spec.agent is None:
        # Say it before any browser setup: this backend never drives one. A resumed run keeps
        # the sdk it was captured with, so switching to hermes in /settings must not block it.
        drivers = [name for name, sdk in SDKS.items() if sdk.agent is not None]
        raise click.ClickException(
            f"the {spec.name} backend engineers a saved capture; it does not drive the browser yet. "
            f"Capture with another sdk ({', '.join(drivers[:-1])} or {drivers[-1]}), then engineer that run with sdk set to {spec.name}."
        )

    sandboxed = sandbox.wanted(context.config_manager, resume)
    if refusal := budget_refusal(sdk, max_cost) or (
        sandbox.refusal(
            spec.name,
            agent_provider,
            own_chrome=agent_provider == "chrome-mcp" and not headless,
            resume=resume,
            language=None if resume else context.config_manager.get("output_language", "python"),
            url=url,
        )
        if sandboxed
        else None
    ):
        console.print(f" [red]error:[/red] {escape(refusal['error'])}")
        return refusal

    if url:
        url = normalize_url(url)

    browser_url = None
    if agent_provider == "chrome-mcp" and not headless:
        browser_url, failure = _chrome_mcp_preflight()
        if failure:
            return failure

    session_note = _session_browser_note(agent_provider, headless, browser_url)
    if session_note:
        console.print(session_note)
    elif agent_provider == "chrome-mcp" and not headless:
        console.print()
        if browser_url:
            console.print(f" [dim]chrome devtools mcp ({browser_url})[/dim]")
            console.print(" [dim]controlling the chrome at that address[/dim]")
        else:
            console.print(" [dim]chrome devtools mcp (auto-connect)[/dim]")
            console.print(" [dim]controlling your real chrome browser[/dim]")
            console.print(" [dim]accept chrome's connection prompt when it appears[/dim]")
        console.print(" [dim]existing sessions, cookies, and auth available[/dim]")
        console.print()
        console.print(" [dim]warning: the agent will execute actions on your browser[/dim]")
        console.print(" [dim]avoid browsing sensitive sites during the session[/dim]")
        console.print()
    elif agent_provider == "chrome-mcp" and headless:
        console.print()
        console.print(" [dim]chrome devtools mcp (headless)[/dim]")
        console.print(" [dim]auto-connect disabled — mcp will spawn its own headless chrome[/dim]")
        console.print()

    elif agent_provider == "agent-browser":
        console.print()
        console.print(
            " [dim]agent-browser: Vercel CLI via shell (Reverse API Engineer does not attach "
            "Playwright/Chrome browser MCP for this provider).[/dim]"
        )
        console.print(
            " [dim]Startup prefers PATH `agent-browser`, otherwise installs via "
            "`npm install -g <pin>` so Chromium pairs with a stable shim (with a banner); "
            "only falls back to `npx -y` if npm cannot run.[/dim]"
        )
        console.print(
            " [dim]First-time Chrome download: `agent-browser install` (add `--with-deps` on Linux).[/dim]"
        )
        console.print()

    if model is None:
        model = default_model_for_configured_sdk(sdk)

    run_id = resume["run_id"] if resume else generate_run_id()
    with working(run_id):
        timestamp = get_timestamp()

        mode_label = agent_provider if agent_provider in ("chrome-mcp", "agent-browser") else "auto"
        if not resume:
            folder = get_har_dir(run_id, output_dir)
            paths = {"har_dir": str(folder)}
            batch = Path(os.environ.get("RAE_BATCH_DIR", ""))
            if batch.parent == folder.parent.parent / "batch" and BATCH_RE.fullmatch(batch.name):
                paths["batch_dir"] = str(batch)
            context.session_manager.add_run(
                run_id=run_id,
                prompt=prompt,
                timestamp=timestamp,
                url=url,
                model=model,
                mode=mode_label,
                sdk=sdk,
                paths=paths,
            )

        try:
            output_language = context.config_manager.get("output_language", "python")
            from ..engines.base import configured_extras

            # An empty --model leaves the choice to the settings.
            options = spec.options(context.config_manager, model or spec.configured_model(context.config_manager), resume)
            enable_sync = local_copy and context.config_manager.get("real_time_sync", False)
            engineer = spec.agent_class()(
                run_id=run_id,
                prompt=prompt,
                output_dir=output_dir,
                agent_provider=agent_provider,
                enable_sync=enable_sync,
                sdk=sdk,
                output_language=output_language,
                extras=configured_extras(context.config_manager),
                interactive=interactive,
                headless=headless,
                start_url=url,
                **options,
            )

            engineer.max_cost, engineer.sandboxed = max_cost, sandboxed
            # A resumed run keeps the language of its client, or takes the setting's when it has none.
            if resume and sandboxed and (refused := sandbox.language_refusal(engineer.output_language)):
                console.print(f" [red]error:[/red] {escape(refused['error'])}")
                return refused
            engineer.on_session = session_recorder(
                run_id, "agent", sdk, model, output_dir, headless=headless, sandboxed=sandboxed, local_copy=enable_sync, options=options
            )
            if resume:
                engineer.resume_session, engineer.cost_before = resume_point(resume)
                # A new browser stretch records its own HAR instead of replacing the run's capture, even when two
                # resumes of the run start in the same second.
                engineer.mcp_run_id = f"{run_id}-{int(time.time())}-{uuid.uuid4().hex[:6]}"

            if json_event_sink is not None:
                from ..output.stream import attach_json_stream_to_engineer

                attach_json_stream_to_engineer(engineer, json_event_sink, mode=mode_label, url=url, command="agent")

            from ..engines.runner import run_engine

            outcome = run_engine(engineer)
            result = outcome.result
            interrupted, cancelled = outcome.stopped == "interrupted", outcome.stopped == "cancelled"

            # Update session with results; a resumed run that wrote no client keeps the one that works.
            if result:
                usage = result.get("usage", {})
                context.session_manager.update_run(
                    run_id=run_id,
                    usage=run_totals(resume.get("usage") or {}, usage) if resume else usage,
                    paths=client_paths(run_id, result, failed=bool(outcome.stopped or _missing_client_error(result))),
                )
                keep_session_cost(run_id, engineer.cost_before, usage)
            elif outcome.usage:
                context.session_manager.update_run(
                    run_id=run_id, usage=run_totals(resume.get("usage") or {}, outcome.usage) if resume else outcome.usage
                )
                keep_session_cost(run_id, engineer.cost_before, outcome.usage)

            return {
                "run_id": run_id,
                "mode": mode_label,
                "script_path": (result or {}).get("script_path"),
                "usage": (result or {}).get("usage") or outcome.usage,
                **outcome.notes.fields(),
                **(
                    {"error": "interrupted"}
                    if interrupted
                    else {"error": "Agent analysis cancelled."}
                    if cancelled
                    else outcome.failed() or {"error": "Agent analysis produced no result."}
                    if result is None
                    else {}
                ),
            }

        except Exception as e:
            message = str(e) or type(e).__name__
            click.echo(f"error: {message}", err=True)
            click.echo(ERROR_CTA, err=True)
            if os.environ.get("RAE_DEBUG") == "1":
                traceback.print_exc(file=sys.stderr)
            else:
                logging.getLogger(__name__).debug("Auto mode failed", exc_info=True)
            return {
                "run_id": run_id,
                "mode": mode_label,
                "script_path": None,
                "usage": {},
                "error": message,
                "error_reported": True,
            }
