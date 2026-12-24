"""One run of an engine, whatever its SDK and mode: from its first turn to its stop, with what it leaves."""

from __future__ import annotations

import asyncio
import contextlib
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from .run_report import RunNotes
from .utils import markup_to_text

if TYPE_CHECKING:
    from .base_engineer import BaseEngineer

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
    with contextlib.suppress(OSError):  # a run that cannot make it reports its own failure to write
        engineer.work_dir.mkdir(parents=True, exist_ok=True)
    try:
        with _reported_errors(engineer) as errors:
            outcome = _run(engineer, errors)
        outcome = replace(outcome, notes=engineer.run_notes(), usage=dict(engineer.usage_metadata), over_budget=engineer.budget_exceeded)
        if outcome.result and outcome.usage:  # a later turn that failed was paid for too
            outcome = replace(outcome, result={**outcome.result, "usage": outcome.usage})
        if outcome.over_budget and outcome.stopped is None:  # a turn that finished before the budget ran out is no success
            outcome = replace(outcome, result=None, failure=engineer._budget_error())
        if outcome.over_budget and (client := engineer.scripts_dir / engineer._get_client_filename()).is_file():
            outcome = replace(outcome, client=str(client))
        return outcome
    finally:
        engineer._run_ended()
        shutil.rmtree(engineer.work_dir, ignore_errors=True)


def _run(engineer: BaseEngineer, errors: list[str]) -> RunOutcome:
    engineer.start_sync()
    try:
        result = asyncio.run(engineer.analyze_and_generate())
        return RunOutcome(result, failure=errors[-1] if errors else None)
    except KeyboardInterrupt as exc:
        result = getattr(exc, "partial_result", None)
        # Python 3.11+ Runner translates SIGINT cancellation to KeyboardInterrupt,
        # with the tagged CancelledError as context.
        if result is None and isinstance(exc.__context__, asyncio.CancelledError):
            result = getattr(exc.__context__, "partial_result", None)
        # On stderr in --json runs, which point stdout there while they run.
        engineer.ui.console.print("\n  [dim]run aborted[/dim]")
        return RunOutcome(result, "interrupted")
    except asyncio.CancelledError as exc:
        return RunOutcome(getattr(exc, "partial_result", None), "cancelled")
    finally:
        engineer.stop_sync()
