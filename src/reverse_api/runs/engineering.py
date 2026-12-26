"""`rae engineer`: a captured run turned into a client, from its HAR or by reopening its session, and the copy left in
./scripts."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markup import escape

from .. import inputs
from ..engines import sandbox
from ..engines.registry import budget_refusal, sdk_for
from ..isolation import policy as isolation
from ..output.payload import _missing_client_error
from ..paths import get_har_dir
from . import context
from .clients import client_languages
from .naming import _slugify, generate_folder_name, safe_folder_name
from .records import has_client, keep_session_cost, output_dir_for, resume_point, run_totals, session_recorder, session_sdk

console = Console()


def _in_session() -> bool:
    from ..repl.ledger import active

    return active() is not None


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
    text: str,
    model: str | None = None,
    output_dir: str | None = None,
    run_id: str | None = None,
    max_cost: float | None = None,
    local_copy: bool = True,
) -> dict[str, Any] | None:
    """A prompt in engineer mode: a known run id re-engineers that run; anything else is an instruction for
    ``run_id``, else for the latest run with a HAR."""
    isolation.require("engineer")
    if context.session_manager.get_run(text):
        return run_engineer(text, model=model, output_dir=output_dir, max_cost=max_cost, local_copy=local_copy)
    target = run_id or (latest_capture() or {}).get("run_id")
    if target is None:
        raise RuntimeError(NO_CAPTURE)
    return run_engineer(
        target, model=model, output_dir=output_dir, additional_instructions=text, max_cost=max_cost, local_copy=local_copy
    )


def _refused_inputs(
    run_id: str, sdk: str, model: str | None, output_dir: str | None, resume: dict[str, Any] | None, *, writes: bool, is_fresh: bool
) -> dict[str, Any] | None:
    config = context.config_manager
    if refused := inputs.refusal(config, sdk, output_dir=output_dir, model=model, resume=resume):
        return refused
    # A client that is there keeps its own language.
    writes = writes and (is_fresh or not client_languages(run_id, output_dir))
    return inputs.language_refusal(config.get("output_language")) if writes else None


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
    max_cost: float | None = None,
    local_copy: bool = True,
) -> dict[str, Any] | None:
    """Shared logic for reverse engineering. ``resume`` is the run's history entry when reopening its session;
    ``local_copy`` also leaves the client under ./scripts."""
    policy = isolation.require("engineer")
    output_dir = output_dir if resume else output_dir_for(run_id, output_dir)  # a session goes on where it was
    if policy.enabled:
        from ..isolation.engineer import run as run_isolated

        if resume:
            isolation.require("resume")
        return run_isolated(
            run_id,
            policy,
            har_path=har_path,
            json_event_sink=json_event_sink,
            prompt=prompt,
            additional_instructions=additional_instructions,
            model=model,
            output_dir=output_dir,
            output_mode=output_mode,
        )
    from ..engines.runner import run_reverse_engineering

    sdk = session_sdk(resume) or context.config_manager.get("sdk", "claude")
    if refused := _refused_inputs(run_id, sdk, model, output_dir, resume, writes=output_mode == "client", is_fresh=is_fresh):
        console.print(f" [red]error:[/red] {escape(refused['error'])}")
        return refused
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
                prompt = run_data.get("prompt") or "Reverse engineer captured APIs"
            # Detect where it was saved
            paths = run_data.get("paths")
            paths = paths if isinstance(paths, dict) else {}
            har_dir = Path(paths.get("har_dir") or get_har_dir(run_id, output_dir))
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

    sandboxed = sandbox.wanted(context.config_manager, resume)
    if refusal := budget_refusal(sdk, max_cost) or (sandbox.refusal(sdk_for(sdk).name, resume=resume) if sandboxed else None):
        console.print(f" [red]error:[/red] {escape(refusal['error'])}")
        return refusal
    enable_sync = local_copy and context.config_manager.get("real_time_sync", True)
    output_language = context.config_manager.get("output_language", "python")
    from ..engines.base import configured_extras

    extras = configured_extras(context.config_manager)
    resume_session, cost_before = resume_point(resume) if resume else (None, 0.0)
    # The run keeps what it spent before, its capture included: a re-engineer adds to it.
    recorded_usage = (resume or context.session_manager.get_run(run_id) or {}).get("usage")
    spent_before = dict(recorded_usage) if isinstance(recorded_usage, dict) else {}
    spec = sdk_for(sdk)
    session_model = spec.model_for_engineer(context.config_manager, model, resume)
    options = spec.options(context.config_manager, session_model, resume)
    on_session = session_recorder(run_id, "engineer", sdk, session_model, output_dir, output_mode, sandboxed=sandboxed, options=options)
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
        extras=extras,
        interactive=interactive,
        json_event_sink=json_event_sink,
        max_cost=max_cost,
        sandboxed=sandboxed,
        resume_session=resume_session,
        cost_before=cost_before,
        on_session=on_session,
        **options,
    )

    # A run stopped before its first turn finished has nothing to copy, only what it spent to record.
    if result and result.get("usage") and not result.get("script_path"):
        context.session_manager.update_run(run_id=run_id, usage=run_totals(spent_before, result["usage"]))
        keep_session_cost(run_id, cost_before, result["usage"])
    if result and result.get("script_path"):
        stopped = result.get("error") == "interrupted" or result.get("error_kind") == "budget_exceeded"
        missing = None if stopped else _missing_client_error(result)
        # Recorded first, so a run keeps what it did even when its copy fails. A missing client keeps its path too,
        # so `run --ls` finds what the agent wrote there, unless the run already has a client that works.
        usage = result.get("usage", {})
        context.session_manager.update_run(
            run_id=run_id,
            sdk=sdk,
            output_mode=output_mode,
            usage=run_totals(spent_before, usage),
            paths={} if missing and has_client(run_id) else {"script_path": result.get("script_path")},
        )
        keep_session_cost(run_id, cost_before, usage)
        if stopped:
            return result  # no final copy of unfinished files; real-time sync may already have copied some
        if missing:
            console.print(f" [red]error:[/red] {escape(missing)}")
            return {**result, "error": missing, "error_kind": "engine_failure", "error_reported": True}
        # Skip manual copy if real-time sync is enabled (files already synced)
        if local_copy and not enable_sync:
            # Automatically copy to current directory with a readable name
            output_dir_path = Path(result["script_path"]).parent
            # A name by Claude would be paid outside the budget.
            name = generate_folder_name(prompt, sdk=sdk) if max_cost is None else _slugify(prompt)
            base_name = safe_folder_name(name, run_id)

            # Choose base path based on output mode
            if output_mode == "docs":
                base_path = Path.cwd() / "docs"
            else:
                base_path = Path.cwd() / "scripts"

            from .sync import sync_directory_once

            local_dir = sync_directory_once(output_dir_path, base_path / base_name)

            from ..repl.ledger import active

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
                from ..repl.ledger import active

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
