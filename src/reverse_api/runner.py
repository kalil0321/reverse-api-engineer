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

    @property
    def announced(self) -> bool:
        """The engine said itself that the run was aborted: it returned its result marked interrupted."""
        return (self.result or {}).get("error") == "interrupted"


def run_engine(engineer: BaseEngineer) -> RunOutcome:
    """Runs the engine to its end with its file sync around it. A stopped run keeps its partial result."""
    engineer.start_sync()
    try:
        result = asyncio.run(engineer.analyze_and_generate())
        # An engine that handles Ctrl-C itself returns what it had, marked interrupted.
        return RunOutcome(result, "interrupted" if isinstance(result, dict) and result.get("error") == "interrupted" else None)
    except KeyboardInterrupt as exc:
        result = getattr(exc, "partial_result", None)
        # Python 3.11+ Runner translates SIGINT cancellation to KeyboardInterrupt,
        # with the tagged CancelledError as context.
        if result is None and isinstance(exc.__context__, asyncio.CancelledError):
            result = getattr(exc.__context__, "partial_result", None)
        return RunOutcome(result, "interrupted")
    except asyncio.CancelledError as exc:
        return RunOutcome(getattr(exc, "partial_result", None), "cancelled")
    finally:
        engineer.stop_sync()
