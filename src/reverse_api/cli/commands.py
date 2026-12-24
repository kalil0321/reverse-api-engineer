from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NoReturn

import click
from rich.console import Console
from rich.markup import escape

from .. import __version__

if TYPE_CHECKING:
    from ..isolation import policy as isolation


class _LazyCall:
    """A callable that imports its target on first call, so read-only commands skip the module."""

    def __init__(self, module: str, name: str) -> None:
        self._module = module
        self._name = name

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        from importlib import import_module

        return getattr(import_module(self._module, __package__), self._name)(*args, **kwargs)


class _LazyModelChoice(click.ParamType):
    """The --model choices, imported only when the option is parsed or its help is shown."""

    name = "choice"

    def __init__(self) -> None:
        self._choice: click.ParamType | None = None

    def _load(self) -> click.ParamType:
        if self._choice is None:
            from ..engines.models import ModelChoice

            self._choice = ModelChoice()
        return self._choice

    def convert(self, value: Any, param: click.Parameter | None, ctx: click.Context | None) -> Any:
        return self._load().convert(value, param, ctx)

    def get_metavar(self, *args: Any, **kwargs: Any) -> str | None:
        return self._load().get_metavar(*args, **kwargs)

    def shell_complete(self, ctx: click.Context, param: click.Parameter, incomplete: str) -> list[Any]:
        return self._load().shell_complete(ctx, param, incomplete)


def _break_as_ctrl_c() -> None:
    """On Windows, Ctrl-Break, the only one that reaches a run of `batch`, stops a run as Ctrl-C does."""
    if sys.platform == "win32":
        import signal

        signal.signal(signal.SIGBREAK, lambda *_: signal.raise_signal(signal.SIGINT))


class _Usd(click.ParamType):
    """A positive, finite amount."""

    name = "USD"

    def convert(self, value: Any, param: click.Parameter | None, ctx: click.Context | None) -> float:
        try:
            amount = float(value)
        except ValueError:
            amount = 0.0
        if not 0 < amount < float("inf"):
            self.fail(f"{value!r} is not an amount above 0", param, ctx)
        return amount


run_agent_capture = _LazyCall("..runs.capture", "run_agent_capture")
run_auto_capture = _LazyCall("..runs.capture", "run_auto_capture")
run_engineer = _LazyCall("..runs.engineering", "run_engineer")
engineer_from_prompt = _LazyCall("..runs.engineering", "engineer_from_prompt")

_LAZY_ATTRIBUTES = {
    "AGENT_JSON_SCHEMA_VERSION": "..output.payload",
    "_build_agent_payload": "..output.payload",
    "_build_engineer_payload": "..output.payload",
    "_missing_client_error": "..output.payload",
    "_quiet_consoles_for_json": "..output.payload",
    "_write_json_line": "..output.payload",
    "_write_json_stdout": "..output.payload",
    "_is_run_id": ".dryrun",
    "build_dry_run_payload": ".dryrun",
    "build_engineer_dry_run_payload": ".dryrun",
    "build_isolated_dry_run_payload": ".dryrun",
    "ModelChoice": "..engines.models",
    "resumable": "..runs.records",
    "normalize_url": "..browser.address",
    "context": "..runs.context",
    "isolation": "..isolation.policy",
}


def __getattr__(name: str) -> Any:
    module = _LAZY_ATTRIBUTES.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    loaded = import_module(module, __package__)
    return loaded if name in ("context", "isolation") else getattr(loaded, name)


def _set_process_title() -> None:
    import setproctitle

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
        from ..output.payload import AGENT_JSON_SCHEMA_VERSION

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


def _isolation_policy(flag: bool) -> isolation.Policy | isolation.IsolationError | None:
    """The isolation policy when it is on, or why it cannot be known; None for an ordinary run."""
    from ..isolation import policy as isolation

    try:
        policy = isolation.current(flag)
    except isolation.IsolationError as e:
        return e
    return policy if policy.enabled else None


def _swallowed(*values: str | None) -> bool:
    """Whether an option took ``--isolated`` as its value, as `-u --isolated` does: the run is treated as isolated."""
    return any(value == "--isolated" for value in values)


def _emit_dry_run(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()
    sys.exit(0 if payload["status"] == "ok" else 1)


def _refuse_isolated(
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


def _choose_effort(level: str | None, model: str | None, *, isolated: bool) -> str | None:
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


def _misuse(message: str, *, as_json: bool, json_stream: bool, build: Callable[[str], dict[str, Any]]) -> NoReturn:
    if as_json or json_stream:
        payload = build(message)
        click.echo(json.dumps({"event": "result", **payload} if json_stream else payload))
    else:
        click.echo(f"error: {message}", err=True)
    sys.exit(2)


def _in_session() -> bool:
    from ..repl.ledger import active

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
    _set_process_title()
    from ..repl.app import run_session

    run_session(mode=mode, model=model, first=(prompt, run) if prompt and run else None, runner=runner, target=target, max_cost=max_cost)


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
    "report": { "outcome": ..., "endpoints": [...], "platform": {"vendor", "tenant", "url"}, "access": {"needs", "note"},
                "pagination": {...}, "items": {"count", "repeated", "limited", "site_total", "total_source", "complete", "check"},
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
    type=_LazyModelChoice(),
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
@click.option("--max-cost", type=_Usd(), default=None, help="Stop the run once it has spent this many USD (claude and opencode SDKs).")
@click.option("--effort", default=None, metavar="LEVEL", help="How hard the model thinks, from low to max; the levels depend on the model.")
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

    _set_process_title()
    isolated = isolated or _swallowed(prompt, url, model, output_dir, effort)
    if url:
        url = normalize_url(url)

    policy = _isolation_policy(isolated)
    if refused := _choose_effort(effort, model, isolated=policy is not None):
        _misuse(
            refused,
            as_json=as_json or dry_run,
            json_stream=json_stream,
            build=lambda m: _build_agent_payload({}, prompt=None, url=None, output_dir=output_dir, error=m, error_kind_hint="misuse"),
        )
    if dry_run and policy is not None:
        _emit_dry_run(build_isolated_dry_run_payload("agent", policy, url=url, model=model, output_dir=output_dir))
    if policy is not None:
        _refuse_isolated(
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
                prompt=prompt, url=url, model=model, output_dir=output_dir, headless=headless
            )
        real_stdout.write(json.dumps(payload) + "\n")
        real_stdout.flush()
        sys.exit(0 if payload["status"] == "ok" else 1)

    no_interactive = no_interactive or as_json or json_stream
    _break_as_ctrl_c()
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

    if interactive and _in_terminal():
        open_session(
            "agent",
            model,
            prompt,
            lambda: run_agent_capture(prompt=prompt, url=url, model=model, output_dir=output_dir, headless=headless, **limits),
            # --url belongs to the first task; the other options stay for the session.
            lambda p, m: run_agent_capture(prompt=p, model=m or model, output_dir=output_dir, headless=headless, **limits),
            max_cost=max_cost,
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
            result = run_agent_capture(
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
    type=_LazyModelChoice(),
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
@click.option(
    "--dry-run",
    is_flag=True,
    help=(
        "Check that the run can be engineered with this configuration, without starting a model. "
        "Implies --json. Exits 0 if all checks pass, 1 if any error."
    ),
)
@click.option("--max-cost", type=_Usd(), default=None, help="Stop the run once it has spent this many USD (claude and opencode SDKs).")
@click.option("--effort", default=None, metavar="LEVEL", help="How hard the model thinks, from low to max; the levels depend on the model.")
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
) -> None:
    """Run reverse engineering on a previous run."""
    from ..output.payload import (
        _build_engineer_payload,
        _missing_client_error,
        _quiet_consoles_for_json,
        _write_json_line,
        _write_json_stdout,
    )
    from .dryrun import _is_run_id, build_engineer_dry_run_payload, build_isolated_dry_run_payload

    _set_process_title()
    isolated = isolated or _swallowed(run_id, prompt, model, output_dir, effort)
    policy = _isolation_policy(isolated)
    # An isolated run echoes neither its prompt nor a RUN_ID that is not one.
    echoed = None if policy is not None else prompt
    shown_id = (run_id or "") if policy is None or (run_id and _is_run_id(run_id)) else ""
    if refused := _choose_effort(effort, model, isolated=policy is not None):
        _misuse(
            refused,
            as_json=as_json or dry_run,
            json_stream=json_stream,
            build=lambda m: _build_engineer_payload(None, run_id=shown_id, prompt=None, fresh=fresh, error=m, error_kind_hint="misuse"),
        )
    if dry_run:
        if policy is not None:
            _emit_dry_run(
                build_isolated_dry_run_payload("engineer", policy, run_id=run_id, model=model, output_dir=output_dir, fresh=fresh)
            )
        _emit_dry_run(build_engineer_dry_run_payload(run_id=run_id, model=model, output_dir=output_dir, fresh=fresh))
    if policy is not None:
        _refuse_isolated(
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

    if interactive and _in_terminal():
        open_session(
            "engineer",
            model,
            prompt or run_id,
            lambda: run_engineer(
                run_id, prompt=main_prompt, additional_instructions=additional, model=model, output_dir=output_dir, is_fresh=fresh,
                **limits,
            ),
            lambda p, m, target=None: engineer_from_prompt(p, m or model, output_dir, target, **limits),
            target=run_id,
            max_cost=max_cost,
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
            result = run_engineer(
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


@main.command(
    epilog="""\b
Examples:
  reverse-api-engineer batch sites.txt -p "list every open job of {url}: title, town, link"
  reverse-api-engineer batch sites.jsonl --parallel 4 --max-cost 0.50 --max-total-cost 10 > results.ndjson
  cat sites.txt | reverse-api-engineer batch - -p "list the products" -o ./runs

\b
FILE holds one site a line, a URL or a JSON object:
  https://example.com/jobs
  {"url": "https://example.org", "prompt": "list the news", "id": "row 12"}
A line's object comes back whole as `input` in its result.

\b
Output: NDJSON on stdout, in the order runs finish, progress on stderr.
  {"event": "result", "index": 0, "input": {...}, "outcome": "ok", "reason": null, ...the fields of `agent --json`...,
   "cost_usd": 0.2, "duration_s": 48.2, "model": "...", "rae_version": "...", "output_dir": "...", "log_path": "..."}
  {"event": "summary", "total": 3, "ok": 2, "failed": 1, "not_run": 0, "skipped": 0, "outcomes": {"ok": 2, "error": 1}, ...}
  outcome: ok | partial | unverified | empty | not_found | blocked | budget | error

\b
Exit codes:
  0  every run succeeded
  1  a run failed, or the batch was interrupted
  2  misuse (unreadable file, a line without a url or a prompt)
"""
)
@click.argument("file", type=click.File("r", encoding="utf-8"))
@click.option("--prompt", "-p", default=None, help="Instruction for every site without its own; {url} is replaced by the site's address.")
@click.option("--parallel", "-j", type=click.IntRange(1, 16), default=2, show_default=True, help="Runs at the same time, each with its own browser.")
@click.option("--max-cost", type=_Usd(), default=None, help="Most USD one run may spend (claude and opencode SDKs).")
@click.option("--effort", default=None, metavar="LEVEL", help="How hard the model thinks, from low to max; the levels depend on the model.")
@click.option("--max-total-cost", type=_Usd(), default=None, help="Most USD the batch may spend, shared between its runs.")
@click.option(
    "--resume",
    type=click.File("r", encoding="utf-8"),
    default=None,
    help="Results of an earlier batch of this file and prompt: the sites it succeeded on are skipped.",
)
@click.option("--model", "-m", type=_LazyModelChoice(), default=None)
@click.option("--output-dir", "-o", default=None, help="Custom output directory.")
@click.option("--headless/--headed", default=True, show_default=True, help="Headed runs with chrome-mcp all drive your own Chrome.")
def batch(
    file: Any,
    prompt: str | None,
    parallel: int,
    max_cost: float | None,
    effort: str | None,
    max_total_cost: float | None,
    resume: Any,
    model: str | None,
    output_dir: str | None,
    headless: bool,
) -> None:
    """Run the agent on a list of sites, several at a time."""
    from ..engines.models import default_model_for_configured_sdk
    from ..engines.registry import budget_refusal
    from ..output.payload import _build_agent_payload
    from ..paths import get_base_output_dir
    from ..runs import context
    from .batch import Options, finished_jobs, read_jobs, run_batch

    _set_process_title()
    if (policy := _isolation_policy(False)) is not None:
        _refuse_isolated(
            "agent", policy, as_json=True, json_stream=True, build=lambda e: _build_agent_payload({}, prompt=None, url=None, error=e)
        )
    try:
        listed = read_jobs(file.read(), prompt)
        done = finished_jobs(resume.read() if resume else "")
    except ValueError as e:  # UnicodeDecodeError included
        click.echo(f"error: {e}", err=True)
        sys.exit(2)
    if refusal := budget_refusal(context.config_manager.get("sdk", "claude"), max_cost or max_total_cost):
        click.echo(f"error: {refusal['error']}", err=True)
        sys.exit(2)

    if refused := _choose_effort(effort, model, isolated=False):
        click.echo(f"error: {refused}", err=True)
        sys.exit(2)

    def emit(line: dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(line) + "\n")
        sys.stdout.flush()

    jobs = []
    for job in listed:
        if done[job.key]:
            done[job.key] -= 1  # a site listed twice is skipped as often as it succeeded
        else:
            jobs.append(job)
    summary = run_batch(
        jobs,
        Options(model, output_dir, headless, parallel, max_cost, max_total_cost, model or default_model_for_configured_sdk() or None, effort),
        get_base_output_dir(output_dir or context.config_manager.get("output_dir")),
        emit,
        lambda text: click.echo(text, err=True),
        skipped=len(listed) - len(jobs),
    )
    sys.exit(0 if summary["status"] == "ok" else 1)


def resume_run(run_id: str, max_cost: float | None = None) -> dict[str, Any] | None:
    """Reopen a past run's SDK session with the SDK it ran on; the user's next message continues that conversation."""
    from ..isolation import policy as isolation
    from ..runs import context
    from ..runs.records import resumable

    isolation.require("resume")
    run = context.session_manager.get_run(run_id)
    if run is None or not resumable(run):
        console.print(f" [dim]run {escape(run_id)} has no saved session to resume[/dim]")
        return None
    session = run["sdk_session"]
    model = session.get("model") or run.get("model") or None
    output_dir = session.get("output_dir")
    if session.get("mode") == "agent":
        provider = str(run["mode"]) if run.get("mode") in ("chrome-mcp", "agent-browser") else "auto"
        result: dict[str, Any] | None = run_auto_capture(
            prompt=run.get("prompt") or "",
            url=run.get("url"),
            model=model,
            output_dir=output_dir,
            agent_provider=provider,
            headless=bool(session.get("headless")),
            resume=run,
            max_cost=max_cost,
        )
        return result
    resumed: dict[str, Any] | None = run_engineer(
        run_id, model=model, output_dir=output_dir, output_mode=session.get("output_mode") or "client", resume=run, max_cost=max_cost
    )
    return resumed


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
    from . import history

    history.list_runs(as_json, full, limit, mode, model, search)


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
    from . import history

    history.show_run(run_id, as_json)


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
    if not list_scripts:
        from ..isolation import policy as isolation
        from ..output.payload import _build_run_payload

        _set_process_title()
        # A client is run by the user, after reviewing it: under isolation rae starts nothing it generated.
        _refuse_isolated(
            "run",
            _isolation_policy(False) or isolation.Policy(False),
            as_json=as_json,
            json_stream=json_stream,
            # The identifier may be a search of the prompts: under isolation it is not repeated.
            build=lambda e: _build_run_payload(identifier="", error=e, error_kind="config_invalid"),
        )
    from . import run as run_command

    run_command.run(ctx, identifier, script_args, file_name, list_scripts, no_interactive, auto_install, as_json, json_stream)
