"""How the command line opens the session, and leaves it."""

from __future__ import annotations

import asyncio
import contextlib
import signal
from collections.abc import Callable
from typing import Any

from ..runs import context
from . import leaving
from .app import Session
from .ledger import activate


def run_session(
    mode: str = "agent",
    model: str | None = None,
    first: tuple[str, Callable[[], Any]] | None = None,
    runner: Callable[..., Any] | None = None,
    target: str | None = None,
    max_cost: float | None = None,
) -> None:
    """Entry point for the interactive CLI: the full-screen session.

    A subcommand hands over its options: ``first`` is its prompt and run, with every option bound, and
    ``runner(prompt, model)`` starts the prompts typed later in ``mode`` with the options that still apply.
    ``target`` is the run engineer mode works on.
    """
    from ..isolation import policy as isolation

    isolation.require("session")
    session = Session()
    session.st.mode = mode
    if model:
        session.st.model = model
    session.first = first
    if max_cost is not None:
        session.limits["max_cost"] = max_cost
    if runner is not None:
        session.runners[mode] = runner
    run = context.session_manager.get_run(target) if target else None
    if run is not None:
        session.st.engineer_target, session.st.engineer_chosen = (str(target), str(run.get("prompt") or "")), True
    session.menus.find_target()
    on_ctrl_c = signal.getsignal(signal.SIGINT)

    def hurried(signum: int, frame: Any) -> None:
        """ctrl+c while a run is being saved, before the user is told what it would lose, does nothing."""
        if session.worker is None or not session.worker.is_alive():
            raise KeyboardInterrupt

    async def until_left() -> None:
        try:
            await session.run()
        finally:
            signal.signal(signal.SIGINT, hurried)

    left = False  # by the user: a session that breaks shows its error instead of the conversation
    try:
        try:
            with contextlib.suppress(KeyboardInterrupt):
                asyncio.run(until_left())
            left = True
        finally:
            signal.signal(signal.SIGINT, hurried)  # also when the session broke before it ran
            # Not the handler from before the session: a shell can start the command with ctrl+c ignored.
            leaving.wrap_up(session, left, told=lambda: signal.signal(signal.SIGINT, signal.default_int_handler))
    finally:
        signal.signal(signal.SIGINT, on_ctrl_c)
        activate(None)  # not before: a run stopped while it started has yet to learn it from the session
    with contextlib.suppress(OSError):
        session.print_transcript()
