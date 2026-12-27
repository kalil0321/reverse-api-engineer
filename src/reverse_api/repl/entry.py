"""How the command line opens the session, and leaves it."""

from __future__ import annotations

import asyncio
import contextlib
import signal
from collections.abc import Callable
from typing import Any

from ..runs import context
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
    left = False  # by the user: a session that breaks shows its error instead of the conversation
    try:
        try:
            with contextlib.suppress(KeyboardInterrupt):
                asyncio.run(session.run())
            left = True
        finally:
            # The loop's handlers went with it. The run is saved all the same when the terminal closes, and on a kill;
            # one more kill exits normally, so atexit runs.
            signal.signal(signal.SIGTERM, lambda *_: signal.signal(signal.SIGTERM, exit_on_signal))
            if hasattr(signal, "SIGHUP"):
                signal.signal(signal.SIGHUP, lambda *_: None)
            # Pressed again before the user is told what it would lose, ctrl+c does nothing.
            on_ctrl_c = signal.signal(signal.SIGINT, lambda *_: None)
            try:
                session.end_worker()  # done already, unless the app itself failed
                try:
                    # At once: the run can take a moment to close. The terminal can be gone.
                    with contextlib.suppress(OSError):
                        if left:
                            session.print_transcript(over=False)
                finally:
                    session.wait_for_run(told=lambda: signal.signal(signal.SIGINT, on_ctrl_c))
            finally:
                signal.signal(signal.SIGINT, on_ctrl_c)
    finally:
        activate(None)  # not before: a run stopped while it started has yet to learn it from the session
    with contextlib.suppress(OSError):
        session.print_transcript()


def exit_on_signal(signum: int, _frame: Any) -> None:
    raise SystemExit(128 + signum)

