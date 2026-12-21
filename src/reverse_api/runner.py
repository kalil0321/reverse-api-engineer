"""One run of an engine, whatever its SDK and mode: from its first turn to its stop, with what it leaves."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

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

    def failed(self) -> dict[str, Any] | None:
        """What a run that ended without a result reports, when its engine said why; the user has seen it."""
        if self.result is not None or self.stopped or not self.failure:
            return None
        return {"error": self.failure, "error_kind": "engine_failure", "error_reported": True}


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
            messages.append(_plain(str(message)))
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


def _plain(message: str) -> str:
    """An error as text: some engines format theirs with Rich markup for the terminal."""
    if "[/" not in message:
        return message
    from rich.errors import MarkupError
    from rich.text import Text

    try:
        return Text.from_markup(message).plain
    except MarkupError:
        return message


def run_engine(engineer: BaseEngineer) -> RunOutcome:
    """Runs the engine to its end with its file sync around it. A stopped run keeps its partial result.

    Engines raise a stop again with ``partial_result``; Ctrl-C is announced here, once.
    """
    with _reported_errors(engineer) as errors:
        return _run(engineer, errors)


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
