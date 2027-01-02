"""`agent`: the agent browses the site and writes the client."""

from __future__ import annotations

import json
import sys

import click

from . import runs, start
from .options import Command, Folder, LazyModelChoice, Usd
from .ready import make_ready
from .start import (
    break_as_ctrl_c,
    choose_credentials,
    choose_effort,
    choose_sandbox,
    emit_dry_run,
    end_as_misuse,
    isolation_policy,
    refuse_isolated,
    set_process_title,
)


@click.command(
    cls=Command,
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
    "report": { "outcome": ..., "endpoints": [...], "platform": {"vendor", "tenant", "url"}, "access": {"needs", "note"},
                "pagination": {...}, "items": {"count", "repeated", "limited", "listed", "lists", "site_total", "total_source", "complete", "check"},
                "fields": {...}, "sample": [...], ... } | null,
    "browser": { "status": "ok" | "failed" | "unused", "calls": ..., "error": ... } | null,
    "warnings": [ { "code": "browser_failed" | "html_in_values" | "incomplete_items" | ..., "message": "..." } ],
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
                | "budget_exceeded" | "secret_in_output" | "interrupted" | "unknown" | null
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
    type=LazyModelChoice(),
    default=None,
)
@click.option("--output-dir", "-o", type=Folder(), default=None, help="Custom output directory.")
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
@click.option("--max-cost", type=Usd(), default=None, help="Stop the run once it has spent this many USD (claude and opencode SDKs).")
@click.option("--effort", default=None, metavar="LEVEL", help="How hard the model thinks, from low to max; the levels depend on the model.")
@click.option("--sandbox", is_flag=True, help="Hold the agent's commands and files in a sandbox (claude and opencode SDKs, not on Windows).")
@click.option("--show-credentials", is_flag=True, help="Let the model see the site's cookies, tokens and passwords, hidden by default.")
@click.option(
    "--isolated",
    is_flag=True,
    is_eager=True,
    help="Run isolated: a local model only, nothing executed, no raw capture kept. Same as the isolated setting or RAE_ISOLATED=1.",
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
    dry_run: bool = False,
    isolated: bool = False,
    max_cost: float | None = None,
    effort: str | None = None,
    sandbox: bool = False,
    show_credentials: bool = False,
) -> None:
    """Run autonomous agent browser session.

    Agent mode runs an integrated capture + reverse-engineering pipeline.
    """
    from ..browser.address import normalize_url
    from ..output.payload import (
        _build_agent_payload,
        _missing_client_error,
        _quiet_consoles_for_json,
        _write_json_line,
        _write_json_stdout,
    )
    from .dryrun import build_dry_run_payload, build_isolated_dry_run_payload

    set_process_title()
    choose_credentials(show_credentials)
    if url:
        url = normalize_url(url)

    policy = isolation_policy(isolated)
    if policy is None:
        make_ready(ask=not (no_interactive or as_json or json_stream) and start.in_terminal(), install=not dry_run)
    if refused := choose_effort(effort, model, isolated=policy is not None) or choose_sandbox(sandbox, isolated=policy is not None):
        end_as_misuse(
            refused,
            as_json=as_json or dry_run,
            json_stream=json_stream,
            build=lambda m: _build_agent_payload({}, prompt=None, url=None, output_dir=output_dir, error=m, error_kind_hint="misuse"),
        )
    if dry_run and policy is not None:
        emit_dry_run(build_isolated_dry_run_payload("agent", policy, url=url, model=model, output_dir=output_dir))
    if policy is not None:
        refuse_isolated(
            "agent",
            policy,
            as_json=as_json,
            json_stream=json_stream,
            build=lambda e: _build_agent_payload({}, prompt=None, url=None, output_dir=output_dir, error=e),
        )

    if dry_run:
        # --dry-run is fundamentally about emitting machine-parseable validation
        # results, so it implies --json (and therefore --no-interactive).
        with _quiet_consoles_for_json() as real_stdout:
            payload = build_dry_run_payload(
                prompt=prompt, url=url, model=model, output_dir=output_dir, headless=headless, max_cost=max_cost
            )
        real_stdout.write(json.dumps(payload) + "\n")
        real_stdout.flush()
        sys.exit(0 if payload["status"] == "ok" else 1)

    no_interactive = no_interactive or as_json or json_stream
    break_as_ctrl_c()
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
    # A folder the user chose, or the path in the JSON result, is where the client is: no second copy in ./scripts.
    limits = {"max_cost": max_cost, "local_copy": not machine_output and output_dir is None}
    from ..runs import context

    saved_in = output_dir or context.config_manager.get("output_dir")

    if interactive and start.in_terminal():
        start.open_session(
            "agent",
            model,
            prompt,
            lambda: runs.run_agent_capture(prompt=prompt, url=url, model=model, output_dir=output_dir, headless=headless, **limits),
            # --url belongs to the first task; the other options stay for the session.
            lambda p, m: runs.run_agent_capture(prompt=p, model=m or model, output_dir=output_dir, headless=headless, **limits),
            max_cost=max_cost,
        )
        return
    if not (prompt and prompt.strip()):
        click.echo("error: --prompt is required outside a terminal", err=True)
        sys.exit(2)

    if not machine_output:
        result = runs.run_agent_capture(
            prompt=prompt,
            url=url,
            model=model,
            output_dir=output_dir,
            interactive=interactive,
            headless=headless,
            **limits,
        )
        if isinstance(result, dict) and "error" in result:
            if interactive and result["error"] == "interrupted":
                return
            if not result.get("error_reported"):
                click.echo(f"error: {result['error'] or 'Agent analysis failed.'}", err=True)
            sys.exit(2 if result.get("error_kind") == "misuse" else 1)
        if isinstance(result, dict) and (missing := _missing_client_error(result)):
            click.echo(f"error: {missing}", err=True)
            sys.exit(1)
        return

    from ..output.stream import make_json_stream_sink

    result = None
    with _quiet_consoles_for_json() as real_stdout:
        sink = (
            make_json_stream_sink(lambda line: _write_json_line(real_stdout, line))
            if json_stream
            else None
        )
        try:
            result = runs.run_agent_capture(
                prompt=prompt,
                url=url,
                model=model,
                output_dir=output_dir,
                interactive=interactive,
                headless=headless,
                json_event_sink=sink,
                **limits,
            )
            payload = _build_agent_payload(result, prompt=prompt, url=url, output_dir=saved_in)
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
    if isinstance(result, dict) and result.get("error_kind") == "misuse":
        sys.exit(2)
    sys.exit(0 if payload["status"] == "ok" else 1)
