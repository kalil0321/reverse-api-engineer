"""One run of an engine, whatever its SDK and mode: from its first turn to its stop, with what it leaves."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from rich.markup import escape

from ..checks.report import RunNotes
from ..privacy.unresolved import stand_in_error
from ..ui.markup import markup_to_text
from .hiding import CannotHide, hide_credentials

if TYPE_CHECKING:
    from .base import BaseEngineer

_UNSET = object()


@dataclass(frozen=True)
class RunOutcome:
    result: dict[str, Any] | None
    """The engine's last finished result, or what it had when the run was stopped; None when it failed."""
    stopped: Literal["interrupted", "cancelled"] | None = None
    """How the run was cut short: Ctrl-C, or its task cancelled (Esc in the session)."""
    failure: str | None = None
    """The last error the engine showed the user, which says why a run without a result failed."""
    notes: RunNotes = field(default_factory=RunNotes)
    usage: dict[str, Any] = field(default_factory=dict)
    """What the run spent, a failed one included."""
    over_budget: bool = False
    client: str | None = None
    """The client a run stopped at its budget had written so far, unchecked."""

    def failed(self) -> dict[str, Any] | None:
        """What a run that ended without a result reports, when its engine said why; the user has seen it."""
        if self.result is not None or self.stopped or not self.failure:
            return None
        return {
            "error": self.failure,
            "error_kind": "budget_exceeded" if self.over_budget else "engine_failure",
            "error_reported": True,
            "usage": self.usage,
            **({"script_path": self.client} if self.client else {}),
        }


@contextmanager
def _reported_errors(engineer: BaseEngineer) -> Iterator[list[str]]:
    """Every engine reports a failure through its UI's ``error``; this keeps what they say during the run."""
    messages: list[str] = []
    uis = {id(ui): ui for ui in (getattr(engineer, "ui", None), getattr(engineer, "opencode_ui", None)) if ui is not None}
    patched: list[tuple[Any, Any]] = []
    for ui in uis.values():
        own = vars(ui).get("error", _UNSET)
        show = ui.error

        def error(message: Any, *args: Any, _show: Any = show, **kwargs: Any) -> Any:
            messages.append(markup_to_text(str(message)))
            return _show(message, *args, **kwargs)

        ui.error = error
        patched.append((ui, own))
    try:
        yield messages
    finally:
        for ui, own in patched:
            if own is _UNSET:
                vars(ui).pop("error", None)
            else:
                ui.error = own


def run_engine(engineer: BaseEngineer) -> RunOutcome:
    """Runs the engine to its end with its file sync around it. A stopped run keeps its partial result.

    Engines raise a stop again with ``partial_result``; Ctrl-C is announced here, once.
    """
    from ..runs import context
    from ..runs.ownership import outputs, record_outputs

    base = engineer.work_dir.parent
    folders = [engineer.work_dir]
    if hasattr(engineer, "scripts_dir"):
        folders.extend([engineer.scripts_dir, base / "messages" / f"{engineer.run_id}.jsonl"])
    if hasattr(engineer, "mcp_run_id"):
        folders.append(base / "har" / engineer.mcp_run_id)
    before = outputs(engineer.run_id, base, folders) if context.session_manager.get_run(engineer.run_id) else {}
    with contextlib.suppress(OSError):  # a run that cannot make it reports its own failure to write
        engineer.work_dir.mkdir(parents=True, exist_ok=True)
    try:
        fresh = getattr(engineer, "is_fresh", False)
        if fresh:
            engineer.existing.remember()
        with _reported_errors(engineer) as errors:
            outcome = _run(engineer, errors)
        outcome = replace(outcome, notes=engineer.run_notes(), usage=dict(engineer.usage_metadata), over_budget=engineer.budget_exceeded)
        if outcome.result and outcome.usage:  # a later turn that failed was paid for too
            outcome = replace(outcome, result={**outcome.result, "usage": outcome.usage})
        if outcome.over_budget and outcome.stopped is None:  # a turn that finished before the budget ran out is no success
            outcome = replace(outcome, result=None, failure=engineer._budget_error())
        if outcome.result is not None and not outcome.stopped and (error := stand_in_error(outcome.notes.warnings)):
            engineer.ui.error(error)
            outcome = replace(outcome, result=None, failure=error, client=outcome.result.get("script_path"))
        if outcome.over_budget and (client := engineer.scripts_dir / engineer._get_client_filename()).is_file():
            outcome = replace(outcome, client=str(client))
        if fresh and outcome.result and not outcome.stopped and not outcome.result.get("error"):
            if failure := engineer.existing.rewrite_error(outcome.notes):
                engineer.ui.error(failure)
                outcome = replace(outcome, result=None, failure=failure, usage=outcome.result.get("usage") or outcome.usage)
        return outcome
    finally:
        try:
            _clean_up(engineer)
        finally:
            record_outputs(engineer.run_id, base, folders, before)


def _clean_up(engineer: BaseEngineer) -> None:
    """Each step runs whatever becomes of the one before; what holds credentials and stayed is named."""
    from ..privacy.run import remove_folder

    stayed: Path | None = None
    try:
        engineer._run_ended()
    finally:
        try:
            stayed = engineer.privacy.close() if engineer.privacy else None
        finally:
            left = [path for path in (stayed, None if remove_folder(engineer.work_dir) else engineer.work_dir) if path]
            for path in left:
                engineer.ui.console.print(f"  [yellow]could not be removed, delete it yourself:[/yellow] {escape(str(path))}")


def _run(engineer: BaseEngineer, errors: list[str]) -> RunOutcome:
    engineer.sync.start()
    try:
        hide_credentials(engineer)
        result = asyncio.run(engineer.analyze_and_generate())
        return RunOutcome(result, failure=errors[-1] if errors else None)
    except CannotHide as error:
        engineer.ui.error(str(error))
        return RunOutcome(None, failure=str(error))
    except KeyboardInterrupt as exc:
        engineer.sync.stopped = True
        result = getattr(exc, "partial_result", None)
        # Python 3.11+ Runner translates SIGINT cancellation to KeyboardInterrupt,
        # with the tagged CancelledError as context.
        if result is None and isinstance(exc.__context__, asyncio.CancelledError):
            result = getattr(exc.__context__, "partial_result", None)
        # On stderr in --json runs, which point stdout there while they run.
        engineer.ui.console.print("\n  [dim]run aborted[/dim]")
        return RunOutcome(result, "interrupted")
    except asyncio.CancelledError as exc:
        engineer.sync.stopped = True
        return RunOutcome(getattr(exc, "partial_result", None), "cancelled")
    finally:
        try:
            if engineer.privacy:
                engineer.privacy.filler.stop()
        finally:
            if engineer.privacy:
                engineer.stand_ins_left = tuple(engineer.privacy.filler.left_over)
            engineer.sync.stop()


def run_reverse_engineering(
    run_id: str,
    har_path: Path,
    prompt: str,
    *,
    sdk: str = "claude",
    json_event_sink: Any = None,
    max_cost: float | None = None,
    sandboxed: bool = False,
    resume_session: str | None = None,
    cost_before: float = 0.0,
    on_session: Callable[[str], None] | None = None,
    **options: Any,
) -> dict[str, Any] | None:
    """Engineer a capture on ``sdk``.

    ``options`` go to its engineer: those every engineer takes (output_dir, output_language,
    interactive...) and the SDK's own, which ``registry.py`` reads from the config. resume_session, cost_before
    and on_session reopen and record the SDK session, see BaseEngineer.
    """
    from . import sandbox
    from .registry import sdk_for

    engineer = sdk_for(sdk).engineer_class()(run_id=run_id, har_path=har_path, prompt=prompt, sdk=sdk, **options)
    engineer.resume_session, engineer.cost_before, engineer.on_session = resume_session, cost_before, on_session

    engineer.max_cost, engineer.sandboxed = max_cost, sandboxed
    if sandboxed and (refused := sandbox.language_refusal(engineer.output_language)):
        engineer.ui.error(refused["error"])
        return refused

    if json_event_sink is not None:
        from ..output.stream import attach_json_stream_to_engineer

        attach_json_stream_to_engineer(engineer, json_event_sink)

    outcome = run_engine(engineer)
    if outcome.stopped:
        # A stopped run keeps what it had done, as an agent run does.
        return {"usage": outcome.usage, **(outcome.result or {}), "error": "interrupted", **outcome.notes.fields()}
    result = outcome.failed() or outcome.result
    return {**result, **outcome.notes.fields()} if result else result
