"""`engineer`: write or change the client of an earlier capture."""

from __future__ import annotations

import json
import sys

import click

from . import runs, start
from .options import Command, Folder, LazyModelChoice, Usd
from .ready import make_ready
from .start import (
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
    "report": { ... } | null,
    "warnings": [ { "code": ..., "message": ... } ],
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
    type=LazyModelChoice(),
    default=None,
)
@click.option("--output-dir", "-o", type=Folder(), default=None, help="Custom output directory.")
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
@click.option(
    "--dry-run",
    is_flag=True,
    help=(
        "Check that the run can be engineered with this configuration, without starting a model. "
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
def engineer(
    run_id: str | None,
    prompt: str | None,
    fresh: bool,
    model: str | None,
    output_dir: str | None,
    no_interactive: bool,
    as_json: bool,
    json_stream: bool,
    dry_run: bool = False,
    isolated: bool = False,
    max_cost: float | None = None,
    effort: str | None = None,
    sandbox: bool = False,
    show_credentials: bool = False,
) -> None:
    """Run reverse engineering on a previous run."""
    from ..output.payload import (
        _build_engineer_payload,
        _missing_client_error,
        _quiet_consoles_for_json,
        _write_json_line,
        _write_json_stdout,
    )
    from ..paths import is_run_id
    from .dryrun import build_engineer_dry_run_payload, build_isolated_dry_run_payload

    set_process_title()
    choose_credentials(show_credentials)
    policy = isolation_policy(isolated)
    if policy is None:
        make_ready(ask=not (no_interactive or as_json or json_stream) and start.in_terminal(), install=not dry_run)
    # An isolated run echoes neither its prompt nor a RUN_ID that is not one.
    echoed = None if policy is not None else prompt
    shown_id = (run_id or "") if policy is None or (run_id and is_run_id(run_id)) else ""
    if refused := choose_effort(effort, model, isolated=policy is not None) or choose_sandbox(sandbox, isolated=policy is not None):
        end_as_misuse(
            refused,
            as_json=as_json or dry_run,
            json_stream=json_stream,
            build=lambda m: _build_engineer_payload(None, run_id=shown_id, prompt=None, fresh=fresh, error=m, error_kind_hint="misuse"),
        )
    if dry_run:
        if policy is not None:
            emit_dry_run(
                build_isolated_dry_run_payload("engineer", policy, run_id=run_id, model=model, output_dir=output_dir, fresh=fresh)
            )
        emit_dry_run(build_engineer_dry_run_payload(run_id=run_id, model=model, output_dir=output_dir, fresh=fresh, max_cost=max_cost))
    if policy is not None:
        refuse_isolated(
            "engineer",
            policy,
            as_json=as_json,
            json_stream=json_stream,
            build=lambda e: _build_engineer_payload(None, run_id=shown_id or "", prompt=None, fresh=fresh, error=e),
        )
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
                prompt=echoed,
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
    # An isolated run has no session: it runs once, and its prompt is not echoed back.
    no_interactive = no_interactive or as_json or json_stream or policy is not None
    interactive = not no_interactive
    machine_output = as_json or json_stream
    limits = {"max_cost": max_cost, "local_copy": not machine_output and output_dir is None}

    if interactive and start.in_terminal():
        start.open_session(
            "engineer",
            model,
            prompt or run_id,
            lambda: runs.run_engineer(
                run_id, prompt=main_prompt, additional_instructions=additional, model=model, output_dir=output_dir, is_fresh=fresh,
                **limits,
            ),
            lambda p, m, target=None: runs.engineer_from_prompt(p, m or model, output_dir, target, **limits),
            target=run_id,
            max_cost=max_cost,
        )
        return
    if not machine_output:
        result = runs.run_engineer(
            run_id,
            prompt=main_prompt,
            additional_instructions=additional,
            model=model,
            output_dir=output_dir,
            is_fresh=fresh,
            interactive=interactive,
            **limits,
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

    from ..output.stream import make_json_stream_sink

    with _quiet_consoles_for_json() as real_stdout:
        sink = (
            make_json_stream_sink(lambda line: _write_json_line(real_stdout, line))
            if json_stream
            else None
        )
        result = None
        try:
            result = runs.run_engineer(
                run_id,
                prompt=main_prompt,
                additional_instructions=additional,
                model=model,
                output_dir=output_dir,
                is_fresh=fresh,
                interactive=interactive,
                json_event_sink=sink,
                **limits,
            )
            payload = _build_engineer_payload(result, run_id=shown_id, prompt=echoed, fresh=fresh)
        except KeyboardInterrupt as e:
            payload = _build_engineer_payload(
                None, run_id=shown_id, prompt=echoed, fresh=fresh, error=e
            )
        except Exception as e:
            # Pass the exception object so _classify_error can use isinstance.
            payload = _build_engineer_payload(
                None, run_id=shown_id, prompt=echoed, fresh=fresh, error=e
            )

        _write_json_stdout(real_stdout, payload, json_stream=json_stream)
    if isinstance(result, dict) and result.get("error_kind") == "misuse":
        sys.exit(2)
    sys.exit(0 if payload["status"] == "ok" else 1)
