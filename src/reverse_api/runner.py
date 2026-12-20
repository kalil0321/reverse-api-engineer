"""One run of an engine, whatever its SDK and mode: from its first turn to its stop, with what it leaves."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from .base_engineer import BaseEngineer


@dataclass(frozen=True)
class RunOutcome:
    result: dict[str, Any] | None
    """The engine's last finished result, or what it had when the run was stopped; None when it failed."""
    stopped: Literal["interrupted", "cancelled"] | None = None
    """How the run was cut short: Ctrl-C, or its task cancelled (Esc in the session)."""


def run_engine(engineer: BaseEngineer) -> RunOutcome:
    """Runs the engine to its end with its file sync around it. A stopped run keeps its partial result.

    Engines raise a stop again with ``partial_result``; Ctrl-C is announced here, once.
    """
    engineer.start_sync()
    try:
        return RunOutcome(asyncio.run(engineer.analyze_and_generate()))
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
