"""What happens between the user leaving the session and the command ending: the open run saves itself."""

from __future__ import annotations

import contextlib
import signal
import time
from collections.abc import Callable
from typing import Any

from .app import Session


def wrap_up(session: Session, left: bool, told: Callable[[], Any]) -> None:
    """Waits for the open run. The app's own signal handlers went with it, so a kill or the terminal closing now only
    says that nobody may be there; one more kill exits normally, so atexit runs."""

    def on_kill(signum: int, _frame: Any) -> None:
        session.killed_at = time.monotonic()
        if signum == signal.SIGTERM:
            signal.signal(signum, exit_on_signal)

    names = [name for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name)]
    for name in names:
        signal.signal(getattr(signal, name), on_kill)
    session.end_worker()  # done already, unless the app itself failed
    try:
        if left:
            with contextlib.suppress(OSError):  # the terminal can be gone
                session.print_transcript(over=False)  # at once: the run can take a moment to close
    finally:
        wait_for_run(session, told)
        for name in names:
            signal.signal(getattr(signal, name), exit_on_signal)


def wait_for_run(session: Session, told: Callable[[], Any], limit: float = 60) -> None:
    """Lets a stopped run close its SDK session, sync its files and save its history, however long it takes: the user
    can leave. ``told`` is called once they know what that would lose. The wait has a ``limit``, in seconds, once
    nobody is there to end it."""
    worker = session.worker
    if worker is None or worker.ident is None:
        return
    now = time.monotonic()
    worker.join(max(0.0, (session.left_at or now) + 0.5 - now))
    if not worker.is_alive():
        return
    alone_since = None if warn(session, " saving the run… ctrl+c leaves now and can lose it") else now
    with contextlib.suppress(KeyboardInterrupt):  # the transcript still prints
        if alone_since is None:
            told()
        while worker.is_alive():
            alone_since = alone_since or session.killed_at
            if alone_since and time.monotonic() > alone_since + limit:
                return
            worker.join(0.2)


def warn(session: Session, text: str) -> bool:
    """Whether the user can see it: stderr can go to a file, and the terminal can be gone."""
    streams = [stream for stream in (session.real_err, session.real_out) if is_terminal(stream)]
    for stream in streams or [session.real_err]:
        with contextlib.suppress(OSError, ValueError, AttributeError):
            print(text, file=stream, flush=True)
            return bool(streams)
    return False


def is_terminal(stream: Any) -> bool:
    """False too for a stream that is closed, or None since the command was started without it."""
    try:
        return bool(stream.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def exit_on_signal(signum: int, _frame: Any) -> None:
    raise SystemExit(128 + signum)
