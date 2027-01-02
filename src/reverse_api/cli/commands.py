from __future__ import annotations

import json
import math
import sys
from typing import Any

import click

from .. import __version__
from . import start
from .agent import agent
from .engineer import engineer
from .options import Amount, Command, Count, Folder, LazyModelChoice, Usd
from .ready import make_ready
from .start import choose_effort, choose_sandbox, isolation_policy, refuse_isolated, set_process_title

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
    """reverse-api-engineer, or rae for short: reverse engineer apis.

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
        if not start.in_terminal():
            click.echo(ctx.get_help(), err=True)
            stream = "stdin" if not sys.stdin.isatty() else "stdout"
            click.echo(
                f"\nerror: no subcommand given and {stream} is not a TTY; "
                "the interactive session requires a terminal.",
                err=True,
            )
            sys.exit(2)
        if isolation_policy(False) is None:
            make_ready(ask=True)
        start.open_session()


main.command_class = Command
main.add_command(agent)


main.add_command(engineer)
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
Results on stdout and in batch/<id>/results.jsonl keep the full input, URL and prompt.

\b
Output: NDJSON on stdout, in the order runs finish, progress on stderr.
  {"event": "result", "index": 0, "input": {...}, "outcome": "ok", "reason": null, ...the fields of `agent --json`...,
   "cost_usd": 0.2, "duration_s": 48.2, "model": "...", "rae_version": "...", "output_dir": "...", "log_path": "..."}
  {"event": "summary", "total": 3, "ok": 2, "failed": 1, "not_run": 0, "skipped": 0, "outcomes": {"ok": 2, "error": 1}, ...}
  outcome: ok | partial | unverified | empty | not_found | blocked | unreachable | budget | error

\b
Exit codes:
  0  every run succeeded
  1  a run failed, or the batch was interrupted
  2  misuse (unreadable file, a line without a url or a prompt)
"""
)
@click.argument("file", type=click.File("r", encoding="utf-8"))
@click.option("--prompt", "-p", default=None, help="Instruction for every site without its own; {url} is replaced by the site's address.")
@click.option("--parallel", "-j", type=Count(16), default=2, show_default=True, help="Runs at the same time.")
@click.option("--max-cost", type=Usd(), default=None, help="Most USD one run may spend (claude and opencode SDKs).")
@click.option("--effort", default=None, metavar="LEVEL", help="How hard the model thinks, from low to max; the levels depend on the model.")
@click.option("--sandbox", is_flag=True, help="Hold the agent's commands and files in a sandbox (claude and opencode SDKs, not on Windows).")
@click.option("--show-credentials", is_flag=True, help="Let the model see the site's cookies, tokens and passwords, hidden by default.")
@click.option("--max-total-cost", type=Usd(), default=None, help="Most USD the batch may spend, shared between its runs.")
@click.option(
    "--resume",
    type=click.File("r", encoding="utf-8"),
    default=None,
    help="Results of an earlier batch of this file and prompt: the sites it succeeded on are skipped.",
)
@click.option("--model", "-m", type=LazyModelChoice(), default=None)
@click.option("--output-dir", "-o", type=Folder(), default=None, help="Custom output directory.")
@click.option("--headless/--headed", default=True, show_default=True, help="Headed runs with chrome-mcp all drive your own Chrome.")
def batch(
    file: Any,
    prompt: str | None,
    parallel: int,
    max_cost: float | None,
    effort: str | None,
    sandbox: bool,
    show_credentials: bool,
    max_total_cost: float | None,
    resume: Any,
    model: str | None,
    output_dir: str | None,
    headless: bool,
) -> None:
    """Run the agent on a list of sites, several at a time."""
    from .. import inputs
    from ..engines.models import default_model_for_configured_sdk
    from ..engines.registry import budget_refusal
    from ..engines.sandbox import agent_refusal
    from ..output.payload import _build_agent_payload
    from ..paths import get_base_output_dir
    from ..runs import context
    from .batch import Options, finished_jobs, read_jobs, run_batch

    set_process_title()
    if (policy := isolation_policy(False)) is not None:
        refuse_isolated(
            "agent", policy, as_json=True, json_stream=True, build=lambda e: _build_agent_payload({}, prompt=None, url=None, error=e)
        )
    make_ready(ask=False)
    try:
        listed = read_jobs(file.read(), prompt)
        done = finished_jobs(resume.read() if resume else "")
    except ValueError as e:  # UnicodeDecodeError included
        click.echo(f"error: {e}", err=True)
        sys.exit(2)
    if refusal := budget_refusal(context.config_manager.get("sdk", "claude"), max_cost or max_total_cost):
        click.echo(f"error: {refusal['error']}", err=True)
        sys.exit(2)

    if refused := choose_effort(effort, model, isolated=False):
        click.echo(f"error: {refused}", err=True)
        sys.exit(2)
    choose_sandbox(sandbox, isolated=False)
    config = context.config_manager
    if refusal := inputs.refusal(
        config, config.get("sdk", "claude"), output_dir=output_dir, language=config.get("output_language"), browser=config.get("agent_provider"),
        model=model,
    ) or agent_refusal(config, headless=headless):  # fmt: skip
        click.echo(f"error: {refusal['error']}", err=True)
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
        Options(
            model, output_dir, headless, parallel, max_cost, max_total_cost,
            model or default_model_for_configured_sdk() or None, effort, sandbox, show_credentials,
        ),  # fmt: skip
        get_base_output_dir(output_dir or context.config_manager.get("output_dir")),
        emit,
        lambda text: click.echo(text, err=True),
        skipped=len(listed) - len(jobs),
    )
    sys.exit(0 if summary["status"] == "ok" else 1)


def _recorded_mode(_ctx: click.Context, _param: click.Parameter, value: str | None) -> str | None:
    from . import history

    return None if value is None else history.recorded_mode(value)


@main.command(
    "list",
    epilog="""\b
Examples:
  reverse-api-engineer list
  reverse-api-engineer list --mode auto --search jobs --json | jq

JSON output (--json) is a flat array (possibly empty []). An argument that is refused gives an object with "error".
""",
)
@click.option("--json", "as_json", is_flag=True, help="Output as flat JSON array.")
@click.option("--full", is_flag=True, help="Show all columns (default: compact view).")
@click.option("--limit", "-n", type=Count(), default=None, help="Limit number of results.")
@click.option(
    "--mode",
    "-m",
    callback=_recorded_mode,
    default=None,
    help="Filter by mode (manual/auto/chrome-mcp/agent-browser).",
)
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
    "purge",
    epilog="""\b
Examples:
  reverse-api-engineer purge abc123def456
  reverse-api-engineer purge --older-than 30
  reverse-api-engineer purge --all --clients --sign-ins

\b
Exit codes:
  0  removed, or nothing to remove
  1  something could not be removed, or a run you named may still be going
  2  misuse (nothing chosen, no such run, or nobody to ask)
  130  stopped by ctrl+c: the run being removed may be gone in part, those after it are whole
""",
)
@click.argument("run_ids", nargs=-1, metavar="[RUN_ID]...")
@click.option("--all", "every", is_flag=True, help="Every run, with the logs of batches and what killed runs left.")
@click.option("--older-than", "days", type=Amount(min=0), default=None, metavar="DAYS",
              help="Days since the last change anywhere in a run, including its client.")
@click.option("--clients", is_flag=True, help=(
    "Remove whole client folders too, including .env, your additions and check results. "
    "Copies synced into your projects stay."
))
@click.option("--sign-ins", is_flag=True, help=(
    "Remove the whole saved profile of rae's own Chrome: sign-ins, browsing history, bookmarks and settings."
))
@click.option("--output-dir", "-o", default=None, help="Only the runs of this folder; without it, those of every folder rae knows.")
@click.option("--yes", "-y", is_flag=True, help="Do not ask.")
@click.option("--dry-run", is_flag=True, help="Say what would go, and remove nothing.")
@click.option("--json", "as_json", is_flag=True, help="Emit one JSON result on stdout.")
def purge_runs(
    run_ids: tuple[str, ...], every: bool, days: float | None, clients: bool, sign_ins: bool, output_dir: str | None, yes: bool,
    dry_run: bool, as_json: bool,
) -> None:  # fmt: skip
    """Remove what rae recorded: the traffic of the runs and their conversations with the model.

    Confirming removes everything in each listed folder, including files you added. In rae's own folder, exact run and batch
    names count even without history. Elsewhere, the history must tie the run or batch to that output folder.

    Running jobs are skipped. Clients stay unless you pass --clients. A run stays in history while its client remains.
    """
    from . import purge

    purge.purge(run_ids, every, days, clients, sign_ins, output_dir, yes, dry_run, as_json)


@main.command(
    "check",
    epilog="""\b
Examples:
  reverse-api-engineer check abc123def456
  reverse-api-engineer check jobs -- --limit 50
  reverse-api-engineer check jobs --json | jq .new_items

\b
Status:
  ok           the client answers as it did
  changed      items or fields are missing, or hold something else
  blocked      the site refused the client
  unreachable  the site did not answer or is down
  failed       the client stopped for another reason

\b
Exit codes:
  0  ok
  1  any other failure or an unaccepted change
  2  misuse or invalid configuration, including a missing run or no JSON printed
""",
)
@click.argument("identifier")
@click.argument("script_args", nargs=-1, type=click.UNPROCESSED)
@click.option("--file", "-f", "file_name", default=None, help="Script to check. Defaults to the client recorded for the run.")
@click.option("--accept", is_flag=True, help="Take this answer as the good one from now on, unless it is an error or a refusal.")
@click.option("--timeout", "seconds", type=Amount(min=1), default=600, show_default=True, help="Seconds to compile and run after setup.")
@click.option("--json", "as_json", is_flag=True, help="Emit one JSON result on stdout.")
def check_script(
    identifier: str, script_args: tuple[str, ...], file_name: str | None, accept: bool, seconds: float, as_json: bool,
) -> None:  # fmt: skip
    """Run a generated client again and say whether its site has changed.

    The first check keeps what the answer looks like; the next ones compare with the last good one.
    """
    from ..isolation import policy as isolation
    from ..output.payload import _build_run_payload

    if not math.isfinite(seconds):
        raise click.BadParameter("enter a finite number of seconds", param_hint="--timeout")
    set_process_title()
    refuse_isolated(
        "check",
        isolation_policy(False) or isolation.Policy(False),
        as_json=as_json,
        json_stream=False,
        build=lambda e: _build_run_payload(identifier="", error=e, error_kind="config_invalid"),
    )
    from . import check as check_command

    check_command.check(identifier, script_args, file_name, accept, as_json, seconds)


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

        set_process_title()
        # A client is run by the user, after reviewing it: under isolation rae starts nothing it generated.
        refuse_isolated(
            "run",
            isolation_policy(False) or isolation.Policy(False),
            as_json=as_json,
            json_stream=json_stream,
            # The identifier may be a search of the prompts: under isolation it is not repeated.
            build=lambda e: _build_run_payload(identifier="", error=e, error_kind="config_invalid"),
        )
    from . import run as run_command

    run_command.run(ctx, identifier, script_args, file_name, list_scripts, no_interactive, auto_install, as_json, json_stream)


@main.command(
    "update",
    epilog="""\b
Exit codes:
  0  updated, or already the latest version
  1  the update failed, or this rae has to be updated another way
""",
)
def update_rae() -> None:
    """Install the latest version of rae, with the tool that installed this one."""
    from . import update

    update.update()
