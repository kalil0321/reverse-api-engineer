from __future__ import annotations

import json
import logging
import os
import sys
import time
import traceback
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import click
import setproctitle
from rich.console import Console
from rich.markup import escape

from . import __version__, context
from .config import DEFAULT_OPENCODE_PROVIDER
from .dry_run import build_dry_run_payload
from .json_output import (
    AGENT_JSON_SCHEMA_VERSION,
    _build_agent_payload,
    _build_engineer_payload,
    _classify_error,
    _missing_client_error,
    _normalize_usage,
    _quiet_consoles_for_json,
    _write_json_line,
    _write_json_stdout,
)
from .model_choices import ModelChoice, default_model_for_configured_sdk
from .sdks import SDKS, sdk_for
from .session import run_output_dir, run_sdk
from .tui import (
    ERROR_CTA,
)
from .utils import (
    build_sdk_effort,
    generate_folder_name,
    generate_run_id,
    get_base_output_dir,
    get_har_dir,
    get_messages_path,
    get_timestamp,
    normalize_url,
    predates_effort,
    recorded_cost,
    safe_folder_name,
)

setproctitle.setproctitle("reverse-api-engineer")
setproctitle.setthreadtitle("reverse-api-engineer")

console = Console()


CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}


@click.group(invoke_without_command=True, context_settings=CONTEXT_SETTINGS)
@click.pass_context
@click.version_option(version=__version__)
@click.option(
    "--json-schema-version",
    "show_schema_version",
    is_flag=True,
    help="Print the agent/engineer JSON schema_version this binary emits and exit.",
)
def main(ctx: click.Context, show_schema_version: bool) -> None:
    """reverse-api-engineer: reverse engineer apis.

    Run without a subcommand to open the interactive session (agent, manual
    and engineer modes); in a terminal, agent and engineer open it too.

    Scripted flags are subcommand-specific: agent, engineer, and run support
    --json, --json-stream, and --no-interactive; list/show support --json.
    Set RAE_DEBUG=1 to include unexpected agent failure tracebacks on stderr.
    See `<cmd> --help` for details. Wrappers that need to gate on the payload
    schema can call `reverse-api-engineer
    --json-schema-version`.
    """
    if show_schema_version:
        click.echo(str(AGENT_JSON_SCHEMA_VERSION))
        ctx.exit(0)

    if ctx.invoked_subcommand is None:
        # The session needs a terminal; without one (CI, agent wrappers that forgot the
        # subcommand) it would block on stdin forever, so print --help and exit 2 (misuse).
        if not _in_terminal():
            click.echo(ctx.get_help(), err=True)
            stream = "stdin" if not sys.stdin.isatty() else "stdout"
            click.echo(
                f"\nerror: no subcommand given and {stream} is not a TTY; "
                "the interactive session requires a terminal.",
                err=True,
            )
            sys.exit(2)
        open_session()


def _in_session() -> bool:
    from .repl.bridge import active

    return active() is not None


def _in_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def open_session(
    mode: str = "agent",
    model: str | None = None,
    prompt: str | None = None,
    run: Callable[[], Any] | None = None,
    runner: Callable[..., Any] | None = None,
    target: str | None = None,
) -> None:
    """The interactive CLI: the full-screen session, in ``mode``.

    A subcommand hands over ``run``, its ``prompt`` with every option bound, and ``runner(prompt, model)``,
    which starts later prompts in that mode with the options that still apply, such as --headless.
    In engineer mode, ``target`` is the run it works on, and the runner also takes it.
    """
    from .repl.app import run_session

    run_session(mode=mode, model=model, first=(prompt, run) if prompt and run else None, runner=runner, target=target)


@main.command(
    epilog="""\b
Examples:
  reverse-api-engineer agent
  reverse-api-engineer agent -p "capture the jobs api" -u https://example.com --no-interactive
  reverse-api-engineer agent -p "capture the jobs api" --json | jq

\b
JSON output schema (--json):
  {
    "schema_version": 1,
    "status": "ok" | "error",
    "run_id": "<id>" | null,
    "prompt": "...",
    "url": "..." | null,
    "mode": "auto" | "chrome-mcp" | "agent-browser" | null,
    "har_path": "/abs/path/recording.har" | null,
    "script_path": "/abs/path/api_client.py" | null,
    "usage": {
      "input_tokens": ...,
      "output_tokens": ...,
      "cache_read_tokens": ...,
      "cache_write_tokens": ...,
      "total_cost_usd": ...,
      "raw": { ... }
    },
    "error": "<message>" | null,
    "error_kind": "misuse" | "config_invalid" | "permission_denied" | "network" | "engine_failure"
                | "secret_in_output" | "interrupted" | "unknown" | null
  }

\b
Exit codes:
  0  success
  1  runtime error (capture or engineering failed)
  2  misuse (e.g. --prompt missing under --no-interactive / --json)
"""
)
@click.option("--prompt", "-p", default=None, help="Instruction for the autonomous agent.")
@click.option("--url", "-u", default=None, help="Optional starting URL.")
@click.option(
    "--model",
    "-m",
    type=ModelChoice(),
    default=None,
)
@click.option("--output-dir", "-o", default=None, help="Custom output directory.")
@click.option(
    "--no-interactive",
    is_flag=True,
    help="Fail fast instead of prompting for missing inputs (intended for scripted/agent usage).",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Emit a single JSON result on stdout (logs go to stderr). Implies --no-interactive.",
)
@click.option(
    "--json-stream",
    "json_stream",
    is_flag=True,
    help="Emit NDJSON progress events on stdout during the run, then a final {\"event\":\"result\",...} line. Implies --no-interactive.",
)
@click.option(
    "--headless",
    is_flag=True,
    help=(
        "Launch the MCP-controlled browser in headless mode (required on machines without an X server). "
        "For chrome-mcp this launches a separate headless Chrome instead of attaching to yours "
        "(auto-connect or chrome_browser_url)."
    ),
)
@click.option(
    "--dry-run",
    is_flag=True,
    help=(
        "Validate prompt/url/config/env without launching the browser. Emits a manifest of what would run + check results. "
        "Implies --json. Exits 0 if all checks pass, 1 if any error."
    ),
)
def agent(
    prompt: str | None,
    url: str | None,
    model: str | None,
    output_dir: str | None,
    no_interactive: bool,
    as_json: bool,
    json_stream: bool,
    headless: bool,
    dry_run: bool,
) -> None:
    """Run autonomous agent browser session.

    Agent mode runs an integrated capture + reverse-engineering pipeline.
    """
    if url:
        url = normalize_url(url)

    if dry_run:
        # --dry-run is fundamentally about emitting machine-parseable validation
        # results, so it implies --json (and therefore --no-interactive).
        with _quiet_consoles_for_json() as real_stdout:
            payload = build_dry_run_payload(
                prompt=prompt, url=url, model=model, output_dir=output_dir, headless=headless
            )
        real_stdout.write(json.dumps(payload) + "\n")
        real_stdout.flush()
        sys.exit(0 if payload["status"] == "ok" else 1)

    no_interactive = no_interactive or as_json or json_stream
    machine_output = as_json or json_stream

    if no_interactive and not (prompt and prompt.strip()):
        if machine_output:
            misuse = _build_agent_payload(
                {},
                prompt=prompt,
                url=url,
                output_dir=output_dir,
                error="--prompt is required in non-interactive/--json mode",
                error_kind_hint="misuse",
            )
            if json_stream:
                misuse = {"event": "result", **misuse}
            click.echo(json.dumps(misuse))
        else:
            click.echo("error: --prompt is required when --no-interactive is set", err=True)
        sys.exit(2)

    # Either flag must suppress the post-generation follow-up prompt that would
    # otherwise block on stdin (`input("  > ")`) inside ClaudeAutoEngineer.
    interactive = not no_interactive

    if interactive and _in_terminal():
        open_session(
            "agent",
            model,
            prompt,
            lambda: run_agent_capture(prompt=prompt, url=url, model=model, output_dir=output_dir, headless=headless),
            # --url belongs to the first task; the other options stay for the session.
            lambda p, m: run_agent_capture(prompt=p, model=m or model, output_dir=output_dir, headless=headless),
        )
        return
    if not (prompt and prompt.strip()):
        click.echo("error: --prompt is required outside a terminal", err=True)
        sys.exit(2)

    if not machine_output:
        result = run_agent_capture(
            prompt=prompt,
            url=url,
            model=model,
            output_dir=output_dir,
            interactive=interactive,
            headless=headless,
        )
        if isinstance(result, dict) and "error" in result:
            if interactive and result["error"] == "interrupted":
                return
            if not result.get("error_reported"):
                click.echo(f"error: {result['error'] or 'Agent analysis failed.'}", err=True)
            sys.exit(1)
        if isinstance(result, dict) and (missing := _missing_client_error(result)):
            click.echo(f"error: {missing}", err=True)
            sys.exit(1)
        return

    from .json_stream import make_json_stream_sink

    with _quiet_consoles_for_json() as real_stdout:
        sink = (
            make_json_stream_sink(lambda line: _write_json_line(real_stdout, line))
            if json_stream
            else None
        )
        try:
            result = run_agent_capture(
                prompt=prompt,
                url=url,
                model=model,
                output_dir=output_dir,
                interactive=interactive,
                headless=headless,
                json_event_sink=sink,
            )
            payload = _build_agent_payload(result, prompt=prompt, url=url, output_dir=output_dir)
        except KeyboardInterrupt as e:
            payload = _build_agent_payload(
                {}, prompt=prompt, url=url, output_dir=output_dir, error=e
            )
        except Exception as e:
            # Pass the exception object so _classify_error can use isinstance
            # (PermissionError → permission_denied, ConnectionError → network, ...)
            payload = _build_agent_payload(
                {}, prompt=prompt, url=url, output_dir=output_dir, error=e
            )

        _write_json_stdout(real_stdout, payload, json_stream=json_stream)
    sys.exit(0 if payload["status"] == "ok" else 1)


def run_manual_capture(
    prompt: str | None = None,
    url: str | None = None,
    reverse_engineer: bool = True,
    model: str | None = None,
    output_dir: str | None = None,
) -> dict[str, Any] | None:
    """Shared logic for manual capture."""
    output_dir = output_dir or context.config_manager.get("output_dir")

    # Manual mode drives a local Playwright browser, which ships in the optional
    # [manual] extra. Fail fast — before prompting the user or recording a run —
    # so a base-only install never leaves a phantom "manual" run in history.
    try:
        from .browser import ManualBrowser
    except ImportError as exc:
        raise click.ClickException(
            "Manual capture mode requires the Playwright browser stack, which is "
            "not installed by default. Install it with:\n\n"
            "    pip install 'reverse-api-engineer[manual]'\n"
            "    playwright install chromium\n\n"
            "(Agent mode does not need this.)"
        ) from exc

    if not prompt:
        raise click.UsageError("a prompt is required")

    run_id = generate_run_id()
    timestamp = get_timestamp()
    sdk = context.config_manager.get("sdk", "claude")

    # Record initial session
    context.session_manager.add_run(
        run_id=run_id,
        prompt=prompt,
        timestamp=timestamp,
        url=url,
        model=model,
        mode="manual",  # Track mode in history
        sdk=sdk,
        paths={"har_dir": str(get_har_dir(run_id, output_dir))},
    )

    from .repl.bridge import active

    browser = ManualBrowser(run_id=run_id, prompt=prompt, output_dir=output_dir)
    session = active()
    if session is not None:
        session.on_stop = browser.stop  # esc ends the browsing; the capture is kept
    try:
        har_path = browser.start(start_url=url)
    finally:
        if session is not None:
            session.on_stop = None
    if browser.stopped:
        # Stopped rather than finished: the capture is saved, and /history can engineer it later.
        return {"run_id": run_id, "error": "interrupted"}

    if reverse_engineer:
        # run_engineer records the run; its result tells the session whether it was stopped.
        return run_engineer(
            run_id=run_id,
            har_path=har_path,
            prompt=prompt,
            model=model,
            output_dir=output_dir,
        )
    else:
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
) -> dict[str, Any] | None:
    """Shared logic for agent capture mode."""
    output_dir = output_dir or context.config_manager.get("output_dir")
    if not prompt:
        raise click.UsageError("a prompt is required")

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
    )


def _session_browser_note(agent_provider: str, headless: bool, browser_url: str | None = None) -> str | None:
    """In the full-screen session, one line about the browser; setup steps only show up if connecting fails."""
    from .repl.bridge import active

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
    from .chrome_mcp import check_auto_connect, check_browser_url, chrome_browser_url

    browser_url = chrome_browser_url(context.config_manager.get)
    if browser_url:
        connection = check_browser_url(browser_url)
        if connection.ok:
            return browser_url, None
        console.print()
        console.print(" [dim]chrome devtools mcp (browser url)[/dim]")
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
) -> dict[str, Any] | None:
    """Auto mode: LLM-driven browser automation + real-time reverse engineering.

    ``resume`` is a past run's history entry: the run reopens its SDK session instead of starting one.
    """
    output_dir = output_dir or context.config_manager.get("output_dir")
    if not prompt:
        raise click.UsageError("a prompt is required")

    # Read once: /settings may change the SDK while the browser is being prepared.
    sdk = _session_sdk(resume) or context.config_manager.get("sdk", "claude")
    spec = sdk_for(sdk)
    if spec.agent is None:
        # Say it before any browser setup: this backend never drives one. A resumed run keeps
        # the sdk it was captured with, so switching to hermes in /settings must not block it.
        drivers = [name for name, sdk in SDKS.items() if sdk.agent is not None]
        raise click.ClickException(
            f"the {spec.name} backend engineers a saved capture; it does not drive the browser yet. "
            f"Capture with another sdk ({', '.join(drivers[:-1])} or {drivers[-1]}), then engineer that run with sdk set to {spec.name}."
        )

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
    timestamp = get_timestamp()

    mode_label = agent_provider if agent_provider in ("chrome-mcp", "agent-browser") else "auto"
    if not resume:
        context.session_manager.add_run(
            run_id=run_id,
            prompt=prompt,
            timestamp=timestamp,
            url=url,
            model=model,
            mode=mode_label,
            sdk=sdk,
            paths={"har_dir": str(get_har_dir(run_id, output_dir))},
        )

    try:
        output_language = context.config_manager.get("output_language", "python")
        engineer = spec.agent_class()(
            run_id=run_id,
            prompt=prompt,
            output_dir=output_dir,
            agent_provider=agent_provider,
            enable_sync=context.config_manager.get("real_time_sync", False),
            sdk=sdk,
            output_language=output_language,
            interactive=interactive,
            headless=headless,
            start_url=url,
            # An empty --model leaves the choice to the settings.
            **spec.options(context.config_manager, model or spec.configured_model(context.config_manager), resume),
        )

        engineer.on_session = _session_recorder(run_id, "agent", sdk, model, output_dir, headless=headless)
        if resume:
            engineer.resume_session, engineer.cost_before = _resume_point(resume)
            # A new browser stretch records its own HAR instead of replacing the run's capture, even when two
            # resumes of the run start in the same second.
            engineer.mcp_run_id = f"{run_id}-{int(time.time())}-{uuid.uuid4().hex[:6]}"

        if json_event_sink is not None:
            from .json_stream import attach_json_stream_to_engineer

            attach_json_stream_to_engineer(
                engineer,
                json_event_sink,
                mode=mode_label,
                url=url,
                command="agent",
            )

        from .runner import run_engine

        outcome = run_engine(engineer)
        result = outcome.result
        interrupted, cancelled = outcome.stopped == "interrupted", outcome.stopped == "cancelled"

        # Update session with results; a resumed run that wrote no client keeps the one that works.
        if result:
            usage = result.get("usage", {})
            missing = not outcome.stopped and _missing_client_error(result)
            context.session_manager.update_run(
                run_id=run_id,
                usage=_run_totals(resume.get("usage") or {}, usage) if resume else usage,
                paths={} if missing and _has_client(run_id) else {"script_path": result.get("script_path")},
            )
            _keep_session_cost(run_id, engineer.cost_before, usage)

        return {
            "run_id": run_id,
            "mode": mode_label,
            "script_path": (result or {}).get("script_path"),
            "usage": (result or {}).get("usage", {}),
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


@main.command(
    epilog="""\b
Examples:
  reverse-api-engineer engineer abc123def456
  reverse-api-engineer engineer abc123def456 -p "add pagination support"
  reverse-api-engineer engineer abc123def456 --fresh -p "extract auth flow only"
  reverse-api-engineer engineer abc123def456 --json | jq

\b
JSON output schema (--json):
  {
    "schema_version": 1,
    "status": "ok" | "error",
    "run_id": "<id>",
    "prompt": "..." | null,
    "fresh": false,
    "script_path": "/abs/path/api_client.py" | null,
    "usage": {
      "input_tokens": ...,
      "output_tokens": ...,
      "cache_read_tokens": ...,
      "cache_write_tokens": ...,
      "total_cost_usd": ...,
      "raw": { ... }
    },
    "error": "<message>" | null,
    "error_kind": "misuse" | "config_invalid" | "permission_denied" | "network" | "engine_failure"
                | "secret_in_output" | "interrupted" | "unknown" | null
  }

\b
Exit codes:
  0  success
  1  runtime error (engineering failed, run not found)
  2  misuse
"""
)
@click.argument("run_id", required=False)
@click.option(
    "--prompt",
    "-p",
    default=None,
    help=(
        "With --fresh: replace the captured run's original goal. "
        "Without --fresh: layered as additional instructions on top of the original prompt."
    ),
)
@click.option(
    "--fresh",
    is_flag=True,
    help="Ignore previously generated scripts and re-engineer from scratch.",
)
@click.option(
    "--model",
    "-m",
    type=ModelChoice(),
    default=None,
)
@click.option("--output-dir", "-o", default=None, help="Custom output directory.")
@click.option(
    "--no-interactive",
    is_flag=True,
    help="Reserved for symmetry with `agent`/`run`; engineer mode is non-interactive by design.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Emit a single JSON result on stdout (logs go to stderr). Implies --no-interactive.",
)
@click.option(
    "--json-stream",
    "json_stream",
    is_flag=True,
    help="Emit NDJSON progress events on stdout during the run, then a final {\"event\":\"result\",...} line. Implies --no-interactive.",
)
def engineer(
    run_id: str | None,
    prompt: str | None,
    fresh: bool,
    model: str | None,
    output_dir: str | None,
    no_interactive: bool,
    as_json: bool,
    json_stream: bool,
) -> None:
    """Run reverse engineering on a previous run."""
    # `run_id` is declared optional at the click level so that wrappers using
    # --json get a JSON misuse payload instead of Click's plain-text "missing
    # argument" error. We re-validate inline to preserve the same exit-2 UX
    # for non-JSON invocations.
    if not run_id:
        machine_output = as_json or json_stream
        if machine_output:
            misuse = _build_engineer_payload(
                None,
                run_id="",
                prompt=prompt,
                fresh=fresh,
                error="RUN_ID is required",
                error_kind_hint="misuse",
            )
            if json_stream:
                with _quiet_consoles_for_json() as real_stdout:
                    _write_json_stdout(real_stdout, misuse, json_stream=True)
            else:
                click.echo(json.dumps(misuse))
        else:
            click.echo("Usage: reverse-api-engineer engineer [OPTIONS] RUN_ID", err=True)
            click.echo("\nError: Missing argument 'RUN_ID'.", err=True)
        sys.exit(2)

    # --fresh treats --prompt as a full replacement of the original goal;
    # without --fresh, --prompt is additive so the captured run's context is preserved.
    main_prompt = prompt if fresh else None
    additional = prompt if (prompt and not fresh) else None
    # Either flag must suppress the post-generation follow-up prompt that
    # would otherwise block on stdin (`input("  > ")`) inside ClaudeEngineer.
    no_interactive = no_interactive or as_json or json_stream
    interactive = not no_interactive
    machine_output = as_json or json_stream

    if interactive and _in_terminal():
        open_session(
            "engineer",
            model,
            prompt or run_id,
            lambda: run_engineer(
                run_id, prompt=main_prompt, additional_instructions=additional, model=model, output_dir=output_dir, is_fresh=fresh
            ),
            lambda p, m, target=None: engineer_from_prompt(p, m or model, output_dir, target),
            target=run_id,
        )
        return
    if not machine_output:
        result = run_engineer(
            run_id,
            prompt=main_prompt,
            additional_instructions=additional,
            model=model,
            output_dir=output_dir,
            is_fresh=fresh,
            interactive=interactive,
        )
        if isinstance(result, dict) and result.get("error_kind") == "misuse":
            sys.exit(2)
        error = result.get("error") if isinstance(result, dict) else "failed" if result is None else None
        if error and not (interactive and error == "interrupted"):
            sys.exit(1)
        if isinstance(result, dict) and (missing := _missing_client_error(result)):
            click.echo(f"error: {missing}", err=True)
            sys.exit(1)
        return

    from .json_stream import make_json_stream_sink

    with _quiet_consoles_for_json() as real_stdout:
        sink = (
            make_json_stream_sink(lambda line: _write_json_line(real_stdout, line))
            if json_stream
            else None
        )
        result = None
        try:
            result = run_engineer(
                run_id,
                prompt=main_prompt,
                additional_instructions=additional,
                model=model,
                output_dir=output_dir,
                is_fresh=fresh,
                interactive=interactive,
                json_event_sink=sink,
            )
            payload = _build_engineer_payload(result, run_id=run_id, prompt=prompt, fresh=fresh)
        except KeyboardInterrupt as e:
            payload = _build_engineer_payload(
                None, run_id=run_id, prompt=prompt, fresh=fresh, error=e
            )
        except Exception as e:
            # Pass the exception object so _classify_error can use isinstance.
            payload = _build_engineer_payload(
                None, run_id=run_id, prompt=prompt, fresh=fresh, error=e
            )

        _write_json_stdout(real_stdout, payload, json_stream=json_stream)
    if isinstance(result, dict) and result.get("error_kind") == "misuse":
        sys.exit(2)
    sys.exit(0 if payload["status"] == "ok" else 1)


NO_CAPTURE = "no run has a HAR to engineer yet · manual mode records one, as does agent mode with agent_provider auto"


def has_capture(run: dict[str, Any]) -> bool:
    """Whether engineer can work on a run: its HAR is still on disk."""
    try:
        har_dir = Path((run.get("paths") or {}).get("har_dir") or get_har_dir(str(run["run_id"]), None))
    except (KeyError, TypeError, ValueError):
        return False
    return (har_dir / "recording.har").exists()


def latest_capture() -> dict[str, Any] | None:
    return next((r for r in context.session_manager.get_history(limit=len(context.session_manager.history)) if has_capture(r)), None)


def engineer_from_prompt(
    text: str, model: str | None = None, output_dir: str | None = None, run_id: str | None = None
) -> dict[str, Any] | None:
    """A prompt in engineer mode: a known run id re-engineers that run; anything else is an instruction for
    ``run_id``, else for the latest run with a HAR."""
    if context.session_manager.get_run(text):
        return run_engineer(text, model=model, output_dir=output_dir)
    target = run_id or (latest_capture() or {}).get("run_id")
    if target is None:
        raise RuntimeError(NO_CAPTURE)
    return run_engineer(target, model=model, output_dir=output_dir, additional_instructions=text)


def run_engineer(
    run_id: str,
    har_path: Path | None = None,
    prompt: str | None = None,
    model: str | None = None,
    output_dir: str | None = None,
    additional_instructions: str | None = None,
    is_fresh: bool = False,
    output_mode: str = "client",
    interactive: bool = True,
    json_event_sink: Callable[[dict[str, Any]], None] | None = None,
    resume: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Shared logic for reverse engineering. ``resume`` is the run's history entry when reopening its session."""
    from .engineer import run_reverse_engineering

    if not har_path or not prompt:
        # Load from history if possible
        run_data = context.session_manager.get_run(run_id)
        if not run_data:
            # Fallback to file search if not in history
            har_dir = get_har_dir(run_id, output_dir)
            har_path = har_dir / "recording.har"
            if not har_path.exists():
                console.print(f" [red]not found:[/red] {escape(run_id)}")
                return None
            if not prompt:
                prompt = "Reverse engineer captured APIs" if output_mode == "client" else "Generate OpenAPI documentation"
        else:
            if not prompt:
                prompt = run_data["prompt"]
            # Detect where it was saved
            paths = run_data.get("paths", {})
            har_dir = Path(paths.get("har_dir") or get_har_dir(run_id, None))
            har_path = har_dir / "recording.har"
            if not har_path.exists() and not resume:
                if run_data.get("mode") == "chrome-mcp":
                    message = (
                        f"run {run_id} was captured with chrome-mcp, which saves no HAR, so engineer cannot "
                        "regenerate it; run `agent` again, or set agent_provider to \"auto\" to keep a HAR"
                    )
                else:
                    message = f"run {run_id} has no HAR at {har_path}"
                console.print(f" [red]error:[/red] {escape(message)}")
                return {"error": message, "error_kind": "misuse", "error_reported": True}

    sdk = _session_sdk(resume) or context.config_manager.get("sdk", "claude")
    enable_sync = context.config_manager.get("real_time_sync", True)
    output_language = context.config_manager.get("output_language", "python")
    resume_session, cost_before = _resume_point(resume) if resume else (None, 0.0)
    # The run keeps what it spent before, its capture included: a re-engineer adds to it.
    spent_before = dict((resume or context.session_manager.get_run(run_id) or {}).get("usage") or {})
    spec = sdk_for(sdk)
    session_model = spec.model_for_engineer(context.config_manager, model, resume)
    on_session = _session_recorder(run_id, "engineer", sdk, session_model, output_dir, output_mode)
    options = spec.options(context.config_manager, session_model, resume)
    result = run_reverse_engineering(
        run_id=run_id,
        har_path=har_path,
        prompt=prompt,
        sdk=sdk,
        output_dir=output_dir,
        enable_sync=enable_sync,
        additional_instructions=additional_instructions,
        is_fresh=is_fresh,
        output_language=output_language,
        output_mode=output_mode,
        interactive=interactive,
        json_event_sink=json_event_sink,
        resume_session=resume_session,
        cost_before=cost_before,
        on_session=on_session,
        **options,
    )


    # A run stopped before its first turn finished has nothing to copy or record.
    if result and result.get("script_path"):
        stopped = result.get("error") == "interrupted"
        missing = None if stopped else _missing_client_error(result)
        # Recorded first, so a run keeps what it did even when its copy fails. A missing client keeps its path too,
        # so `run --ls` finds what the agent wrote there, unless the run already has a client that works.
        usage = result.get("usage", {})
        context.session_manager.update_run(
            run_id=run_id,
            sdk=sdk,
            output_mode=output_mode,
            usage=_run_totals(spent_before, usage),
            paths={} if missing and _has_client(run_id) else {"script_path": result.get("script_path")},
        )
        _keep_session_cost(run_id, cost_before, usage)
        if stopped:
            return result  # no final copy of unfinished files; real-time sync may already have copied some
        if missing:
            console.print(f" [red]error:[/red] {escape(missing)}")
            return {**result, "error": missing, "error_kind": "engine_failure", "error_reported": True}
        # Skip manual copy if real-time sync is enabled (files already synced)
        if not enable_sync:
            # Automatically copy to current directory with a readable name
            output_dir_path = Path(result["script_path"]).parent
            base_name = safe_folder_name(generate_folder_name(prompt, sdk=sdk), run_id)

            # Choose base path based on output mode
            if output_mode == "docs":
                base_path = Path.cwd() / "docs"
            else:
                base_path = Path.cwd() / "scripts"

            from .sync import get_available_directory

            # Get available directory (won't overwrite existing non-empty dirs)
            local_dir = get_available_directory(base_path, base_name)
            local_dir.mkdir(parents=True, exist_ok=True)

            import shutil

            for item in output_dir_path.iterdir():
                if item.is_file():
                    shutil.copy2(item, local_dir / item.name)

            from .repl.bridge import active

            # The session's card already names a client; there only docs and the copy are news.
            if (session := active()) is not None:
                if output_mode == "docs":
                    session.docs_ready(Path(result["script_path"]))
                session.copied(local_dir.resolve())
            elif output_mode == "docs":
                console.print(" [dim]>[/dim] [white]documentation complete[/white]")
                console.print(f" [dim]>[/dim] [white]{escape(result['script_path'])}[/white]")
                console.print(f" [dim]>[/dim] [white]copied to ./docs/{local_dir.name}[/white]\n")
            else:
                console.print(" [dim]>[/dim] [white]decoding complete[/white]")
                console.print(f" [dim]>[/dim] [white]{escape(result['script_path'])}[/white]")
                console.print(f" [dim]>[/dim] [white]copied to ./scripts/{local_dir.name}[/white]\n")
        elif _in_session():
            if output_mode == "docs":
                from .repl.bridge import active

                if (session := active()) is not None:
                    session.docs_ready(Path(result["script_path"]))
        else:
            # With sync enabled, just show completion
            if output_mode == "docs":
                console.print(" [dim]>[/dim] [white]documentation complete[/white]")
            else:
                console.print(" [dim]>[/dim] [white]decoding complete[/white]")
            console.print(f" [dim]>[/dim] [white]{escape(result['script_path'])}[/white]\n")
    return result


def _has_client(run_id: str) -> bool:
    """Whether the run's recorded client exists, which a later attempt that wrote none must not replace."""
    recorded = ((context.session_manager.get_run(run_id) or {}).get("paths") or {}).get("script_path")
    return isinstance(recorded, str) and Path(recorded).is_file()


def resumable(run: dict[str, Any] | None) -> bool:
    return bool(((run or {}).get("sdk_session") or {}).get("id"))



def _session_sdk(resume: dict[str, Any] | None) -> str | None:
    """The SDK a resumed run's session belongs to; sessions saved before the SDK was recorded were Claude's."""
    if not resume:
        return None
    return str(resume["sdk_session"].get("sdk") or "claude")


def _resume_point(resume: dict[str, Any]) -> tuple[str, float]:
    """The session to reopen and what that session (not the whole run) had cost so far."""
    session = resume["sdk_session"]
    # Sessions saved before their own cost was kept fall back to the run's total, which was theirs then.
    cost = session["cost"] if "cost" in session else (resume.get("usage") or {}).get("estimated_cost_usd")
    return str(session["id"]), float(cost or 0)


def _session_recorder(
    run_id: str, mode: str, sdk: str, model: str | None, output_dir: str | None, output_mode: str = "client", headless: bool = False
) -> Callable[[str], None]:
    """Saves an engine's SDK session on its run as soon as the SDK names it, so even a cut-short run can be resumed.

    The session keeps what reopening it needs: its SDK and model, and the output folder, which fixes the
    workspace the SDK filed the session under.
    """
    session: dict[str, Any] = {
        "mode": mode,
        "sdk": sdk,
        "model": model,
        "output_dir": str(get_base_output_dir(output_dir).resolve()),
        "output_mode": output_mode,
    }
    if sdk == "opencode":
        session["provider"] = context.config_manager.get("opencode_provider", DEFAULT_OPENCODE_PROVIDER)
    if sdk == "claude" and not predates_effort(model):
        from .repl.view import default_effort

        # The effort the run thinks at, for the card a resume replays.
        session["effort"] = build_sdk_effort(model).get("effort") or default_effort(model)
    if sdk == "codex" and context.config_manager.get("codex_effort"):
        session["effort"] = context.config_manager.get("codex_effort")
    if headless:
        session["headless"] = True  # a resume keeps its own browser rather than attaching to the user's Chrome
    return lambda sid: context.session_manager.update_run(run_id=run_id, sdk_session={**session, "id": sid, "cost": 0.0})


def _keep_session_cost(run_id: str, cost_before: float, usage: dict[str, Any]) -> None:
    """Stores the session's own running cost: what a later resume takes off the SDK's whole-session total."""
    session = (context.session_manager.get_run(run_id) or {}).get("sdk_session")
    if session:
        cost = cost_before + float(usage.get("estimated_cost_usd") or 0)
        context.session_manager.update_run(run_id=run_id, sdk_session={**session, "cost": cost})


def _counter(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _run_totals(before: dict[str, Any], now: dict[str, Any]) -> dict[str, Any]:
    """A resumed run's usage: every counter of this stretch (tokens, costs, whatever the SDK reports) added to the run's."""
    totals = {**before, **now}
    for key, value in now.items():
        if _counter(value) and _counter(before.get(key)):
            totals[key] = before[key] + value
    return totals


def resume_run(run_id: str) -> dict[str, Any] | None:
    """Reopen a past run's SDK session with the SDK it ran on; the user's next message continues that conversation."""
    run = context.session_manager.get_run(run_id)
    if run is None or not resumable(run):
        console.print(f" [dim]run {escape(run_id)} has no saved session to resume[/dim]")
        return None
    session = run["sdk_session"]
    model = session.get("model") or run.get("model") or None
    output_dir = session.get("output_dir")
    if session.get("mode") == "agent":
        provider = str(run["mode"]) if run.get("mode") in ("chrome-mcp", "agent-browser") else "auto"
        return run_auto_capture(
            prompt=run["prompt"],
            url=run.get("url"),
            model=model,
            output_dir=output_dir,
            agent_provider=provider,
            headless=bool(session.get("headless")),
            resume=run,
        )
    return run_engineer(run_id, model=model, output_dir=output_dir, output_mode=session.get("output_mode") or "client", resume=run)


def _local_copies() -> dict[frozenset[str], str]:
    """The folders of ./scripts by the names of their files: a run's scripts copied there keep their names."""
    copies: dict[frozenset[str], str] = {}
    local_scripts = Path.cwd() / "scripts"
    if local_scripts.is_dir():
        for subdir in local_scripts.iterdir():
            if subdir.is_dir():
                names = frozenset(f.name for f in subdir.iterdir() if f.is_file())
                if names:
                    copies.setdefault(names, f"./scripts/{subdir.name}/")
    return copies


def _run_dir(recorded: Path | None, default: Path) -> Path:
    """A run's folder where the run recorded it, such as under its --output-dir, else under the configured output folder."""
    return default if recorded is None or (not recorded.exists() and default.exists()) else recorded


def _get_run_details(
    run: dict, base_dir: Path | None = None, local_copies: dict[frozenset[str], str] | None = None
) -> dict:
    """Enrich a history entry with filesystem info."""
    run_id = run.get("run_id", "")
    if base_dir is None:
        base_dir = get_base_output_dir(context.config_manager.get("output_dir"))
    # The recorded file also tells a docs run's folder, docs/<run_id>, from a client's.
    script_path = (run.get("paths") or {}).get("script_path")
    run_base = Path(run_output_dir(run) or base_dir)
    folder = "docs" if run.get("output_mode") == "docs" else "scripts"
    script_dir = _run_dir(Path(script_path).parent if script_path else run_base / folder / run_id, base_dir / folder / run_id)

    files = []
    if script_dir.exists():
        files = sorted(f.name for f in script_dir.iterdir() if f.is_file())

    local_path = None
    if files:
        local_path = (_local_copies() if local_copies is None else local_copies).get(frozenset(files))

    cost = recorded_cost(run.get("usage"))

    return {
        "run_id": run_id,
        "prompt": run.get("prompt", ""),
        "timestamp": run.get("timestamp", ""),
        "model": run.get("model", ""),
        "mode": run.get("mode", ""),
        "sdk": run_sdk(run) or "",
        "cost": cost,
        "script_dir": str(script_dir),
        "files": files,
        "file_count": len(files),
        "local_path": local_path,
    }


@main.command(
    "list",
    epilog="""\b
Examples:
  reverse-api-engineer list
  reverse-api-engineer list --mode auto --search jobs --json | jq

JSON output (--json) is always a flat array (possibly empty []).
""",
)
@click.option("--json", "as_json", is_flag=True, help="Output as flat JSON array.")
@click.option("--full", is_flag=True, help="Show all columns (default: compact view).")
@click.option("--limit", "-n", type=int, default=None, help="Limit number of results.")
@click.option("--mode", "-m", type=str, default=None, help="Filter by mode (auto/manual/agent/engineer).")
@click.option("--model", type=str, default=None, help="Filter by model name.")
@click.option("--search", "-s", type=str, default=None, help="Case-insensitive substring match on prompt.")
def list_runs(as_json: bool, full: bool, limit: int | None, mode: str | None, model: str | None, search: str | None) -> None:
    """List generated scripts and runs with optional filters."""
    from rich.table import Table
    from rich.text import Text

    runs = list(context.session_manager.history)

    if mode:
        runs = [r for r in runs if r.get("mode", "") == mode]
    if model:
        runs = [r for r in runs if model.lower() in (r.get("model") or "").lower()]
    if search:
        runs = [r for r in runs if search.lower() in (r.get("prompt") or "").lower()]

    if not runs:
        if as_json:
            click.echo(json.dumps([]))
        elif not context.session_manager.history:
            console.print("No runs found.", style="dim")
        else:
            console.print("No matching runs found.")
        return

    if limit is not None:
        runs = runs[:limit]

    base_dir = get_base_output_dir(context.config_manager.get("output_dir"))
    # Only --json shows local_path.
    local_copies = _local_copies() if as_json else {}
    results = [_get_run_details(r, base_dir, local_copies) for r in runs]

    if as_json:
        click.echo(json.dumps(results, indent=2))
        return

    if full:
        table = Table(show_lines=False)
        table.add_column("run_id", style="cyan")
        table.add_column("prompt", max_width=40)
        table.add_column("timestamp")
        table.add_column("model")
        table.add_column("mode")
        table.add_column("sdk")
        table.add_column("cost", justify="right")
        table.add_column("script_dir")
        table.add_column("files", justify="right")
        for r in results:
            prompt = r["prompt"][:40] + ("..." if len(r["prompt"]) > 40 else "")
            cost_str = f"${r['cost']:.2f}" if r["cost"] is not None else ""
            cells = (
                r["run_id"],
                prompt,
                r["timestamp"] or "",
                r["model"] or "",
                r["mode"] or "",
                r["sdk"] or "",
                cost_str,
                r["script_dir"],
                str(r["file_count"]),
            )
            table.add_row(*map(Text, cells))
    else:
        table = Table(show_lines=False)
        table.add_column("run_id", style="cyan")
        table.add_column("prompt", max_width=40)
        table.add_column("timestamp")
        table.add_column("script_dir")
        for r in results:
            prompt = r["prompt"][:40] + ("..." if len(r["prompt"]) > 40 else "")
            table.add_row(*map(Text, (r["run_id"], prompt, r["timestamp"] or "", r["script_dir"])))

    console.print(table)


@main.command(
    "show",
    epilog="""\b
Examples:
  reverse-api-engineer show
  reverse-api-engineer show <run_id> --json | jq

\b
Exit codes (--json):
  0  run found
  1  run not found / no history
""",
)
@click.argument("run_id", required=False)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON object.")
def show_run(run_id: str | None, as_json: bool) -> None:
    """Show detailed info for a specific run."""
    from rich.table import Table
    from rich.text import Text

    def _show_error_payload(message: str, rid: str | None = None) -> dict:
        return {
            "schema_version": AGENT_JSON_SCHEMA_VERSION,
            "status": "error",
            "run_id": rid,
            "error": message,
            "error_kind": _classify_error(message, default="engine_failure"),
        }

    if run_id:
        run = context.session_manager.get_run(run_id)
    elif context.session_manager.history:
        run = context.session_manager.history[0]
    else:
        if as_json:
            click.echo(json.dumps(_show_error_payload("no runs found")))
            sys.exit(1)
        console.print("No runs found.", style="dim")
        return

    if run is None:
        if as_json:
            click.echo(json.dumps(_show_error_payload("run not found", run_id)))
            sys.exit(1)
        console.print(f"Run not found: {escape(run_id or '')}")
        return

    details = _get_run_details(run)
    rid = details["run_id"]
    output_dir = context.config_manager.get("output_dir")
    base_dir = get_base_output_dir(output_dir)

    # Extra fields
    details["url"] = run.get("url")
    details["output_mode"] = run.get("output_mode", "client")

    # Each SDK names its cache counts differently; the keys of show --json stay Claude's.
    usage = _normalize_usage(run.get("usage"))
    details["input_tokens"] = usage.get("input_tokens", 0)
    details["output_tokens"] = usage.get("output_tokens", 0)
    details["cache_creation_input_tokens"] = usage.get("cache_write_tokens", 0)
    details["cache_read_input_tokens"] = usage.get("cache_read_tokens", 0)

    # Artifact paths with existence
    recorded_har = (run.get("paths") or {}).get("har_dir")
    har_dir = _run_dir(Path(recorded_har) if recorded_har else None, base_dir / "har" / rid)
    messages_path = _run_dir(get_messages_path(rid, run_output_dir(run) or output_dir), get_messages_path(rid, output_dir))
    script_dir = Path(details["script_dir"])

    details["har_dir"] = str(har_dir)
    details["har_dir_exists"] = har_dir.exists()
    details["messages_path"] = str(messages_path)
    details["messages_path_exists"] = messages_path.exists()
    details["script_dir_exists"] = script_dir.exists()

    # HAR entry count
    har_entries = None
    if har_dir.exists():
        recording = har_dir / "recording.har"
        if recording.exists():
            try:
                har_data = json.loads(recording.read_text(encoding="utf-8-sig"))
                har_entries = len(har_data.get("log", {}).get("entries", []))
            except Exception:
                pass
    details["har_entries"] = har_entries

    if as_json:
        details["schema_version"] = AGENT_JSON_SCHEMA_VERSION
        details["status"] = "ok"
        details["error"] = None
        details["error_kind"] = None
        click.echo(json.dumps(details, indent=2))
        return

    # Rich table output
    table = Table(show_header=False, show_lines=True)
    table.add_column(style="bold cyan")
    table.add_column()

    def _path_val(path_str: str, exists: bool) -> Text:
        t = Text(path_str + " ")
        t.append("✓" if exists else "✗", style="green" if exists else "red")
        return t

    rows: list[tuple[str, Text | str | None]] = [
        ("prompt", details["prompt"]),
        ("timestamp", details["timestamp"]),
        ("model", details["model"]),
        ("mode", details["mode"]),
        ("sdk", details["sdk"]),
        ("output_mode", details["output_mode"]),
        ("url", details.get("url")),
        ("cost", f"${details['cost']:.2f}" if details["cost"] is not None else None),
        ("input_tokens", str(details["input_tokens"])),
        ("output_tokens", str(details["output_tokens"])),
        ("cache_creation", str(details["cache_creation_input_tokens"])),
        ("cache_read", str(details["cache_read_input_tokens"])),
        ("har_dir", _path_val(details["har_dir"], details["har_dir_exists"])),
        ("har_entries", str(har_entries) if har_entries is not None else None),
        ("script_dir", _path_val(details["script_dir"], details["script_dir_exists"])),
    ]

    files = details["files"]
    if files:
        rows.append(("files", ", ".join(files) + f" ({len(files)})"))

    rows.append(("local_path", details.get("local_path")))
    rows.append(("messages", _path_val(details["messages_path"], details["messages_path_exists"])))

    for key, val in rows:
        if val is None or val == "":
            continue
        table.add_row(key, val if isinstance(val, Text) else Text(str(val)))

    console.print(f"\nRun {rid}")
    console.print(table)


@main.command(
    "run",
    epilog="""\b
Examples:
  reverse-api-engineer run a450e520ca30
  reverse-api-engineer run ashby --ls
  reverse-api-engineer run ashby --file api_client.py -- --org acme --limit 10
  reverse-api-engineer run a450e520ca30 --file api_client.py --no-interactive --auto-install
  reverse-api-engineer run a450e520ca30 --file api_client.py --json | jq
  reverse-api-engineer run a450e520ca30 --file api_client.py --json-stream

\b
Exit codes:
  <script's exit code>  the underlying script's return code (0 on success)
  1                     no script found for the run
  non-zero              missing --file when multiple scripts exist under --no-interactive
""",
)
@click.argument("identifier")
@click.argument("script_args", nargs=-1, type=click.UNPROCESSED)
@click.option("--file", "-f", "file_name", default=None, help="Script filename to run (e.g. api_client.py).")
@click.option("--ls", "list_scripts", is_flag=True, help="List available scripts without executing.")
@click.option(
    "--no-interactive",
    is_flag=True,
    help="Fail fast on script-picker / missing-dependency prompts (intended for scripted/agent usage).",
)
@click.option(
    "--auto-install",
    is_flag=True,
    help="Auto-install missing dependencies on retry without prompting (implies --no-interactive for the picker).",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Emit one JSON result on stdout with captured script stdout/stderr. Implies --no-interactive.",
)
@click.option(
    "--json-stream",
    "json_stream",
    is_flag=True,
    help='Emit NDJSON progress events on stdout, then a final {"event":"result",...} line. Implies --no-interactive.',
)
@click.pass_context
def run_script(
    ctx: click.Context,
    identifier: str,
    script_args: tuple[str, ...],
    file_name: str | None,
    list_scripts: bool,
    no_interactive: bool,
    auto_install: bool,
    as_json: bool,
    json_stream: bool,
) -> None:
    """Run a generated script from a previous run.

    IDENTIFIER is a run ID or search term to match against prompts.
    Any extra arguments after the identifier are passed to the script.

    Examples:

        reverse-api-engineer run a450e520ca30

        reverse-api-engineer run ashby --ls

        reverse-api-engineer run ashby --file api_client.py

        reverse-api-engineer run ashby -- --org acme --limit 10
    """
    from . import run_command

    run_command.run(ctx, identifier, script_args, file_name, list_scripts, no_interactive, auto_install, as_json, json_stream)


if __name__ == "__main__":
    main()
