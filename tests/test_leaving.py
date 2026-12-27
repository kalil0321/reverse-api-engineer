"""Tests for what happens between leaving the session and the command ending."""

import signal
import threading
import time
from unittest.mock import MagicMock

import pytest

from reverse_api.repl import entry, leaving


class Leaving:
    """A session the user leaves while its run takes ``saving`` seconds to save itself."""

    def __init__(self, session, monkeypatch, saving: float) -> None:
        self.session, self.order, self.at = session, [], {}
        self.on_ctrl_c = signal.default_int_handler  # what the shell left: ignored when the tests run in the background
        self.err = MagicMock(isatty=lambda: True, write=lambda text: self.happens("told") if text.strip() else None)
        self.out = MagicMock(isatty=lambda: False)
        end_worker = session.end_worker

        class Run(threading.Thread):
            def is_alive(run) -> bool:  # noqa: N805
                self.happens("waiting", keep=False)
                return super().is_alive()

        async def run() -> None:
            session.worker = Run(target=save, daemon=True)
            session.worker.start()

        def save() -> None:
            time.sleep(saving)
            self.happens("saved")

        monkeypatch.setattr(entry, "Session", lambda: session)
        monkeypatch.setattr(session, "run", run)
        monkeypatch.setattr(session, "real_err", self.err)
        monkeypatch.setattr(session, "real_out", self.out)
        monkeypatch.setattr(session, "end_worker", lambda: (self.happens("ending", keep=False), end_worker()))
        monkeypatch.setattr(session, "print_transcript", lambda over=True: self.happens("over" if over else "printing", keep=over))

    def happens(self, what: str, keep: bool = True) -> None:
        if keep:
            self.order.append(what)
        if action := self.at.pop(what, None):
            action()

    def presses(self, signum: int, name: str = "pressed"):
        return lambda: (self.order.append(name), signal.raise_signal(signum))

    def leave(self) -> list[str]:
        names = [signal.SIGINT, signal.SIGTERM, *([signal.SIGHUP] if hasattr(signal, "SIGHUP") else [])]
        before = {signum: signal.getsignal(signum) for signum in names}
        signal.signal(signal.SIGINT, self.on_ctrl_c)
        try:
            entry.run_session()
            assert signal.getsignal(signal.SIGINT) is self.on_ctrl_c
            assert signal.getsignal(signal.SIGTERM) is leaving.exit_on_signal
        finally:
            for signum, handler in before.items():
                signal.signal(signum, handler)
        return self.order


@pytest.fixture
def leaver(app_session, monkeypatch):
    return lambda saving: Leaving(app_session[0], monkeypatch, saving)


@pytest.mark.parametrize("when", ["ending", "printing", "waiting"])
def test_a_hurried_second_ctrl_c_loses_nothing_before_the_user_is_told(leaver, when):
    user = leaver(0.9)
    user.at[when] = user.presses(signal.SIGINT)
    assert user.leave() == ["pressed", "told", "saved", "over"]


def test_ctrl_c_as_the_app_closes_loses_nothing(leaver, monkeypatch):
    user = leaver(0.9)
    real = signal.signal

    def press_first(signum, handler):
        if signum == signal.SIGTERM and "pressed" not in user.order:
            user.presses(signal.SIGINT)()
        return real(signum, handler)

    monkeypatch.setattr(leaving.signal, "signal", press_first)
    assert user.leave() == ["pressed", "told", "saved", "over"]


def test_ctrl_c_stops_the_wait_once_the_user_is_told(leaver):
    user = leaver(20)
    told = user.presses(signal.SIGINT)
    user.at["waiting"] = lambda: user.at.update(waiting=lambda: user.at.update(waiting=told))
    started = time.monotonic()
    order = user.leave()
    assert order == ["told", "pressed", "over"] and time.monotonic() - started < 5


def test_the_wait_has_no_limit_while_the_user_can_end_it(leaver, monkeypatch):
    user = leaver(1.5)
    monkeypatch.setattr(leaving.wait_for_run, "__defaults__", (0.1,))
    assert user.leave() == ["told", "saved", "over"]


def test_ctrl_c_stops_the_wait_even_when_the_shell_had_it_ignored(leaver):
    user = leaver(20)
    user.on_ctrl_c = signal.SIG_IGN
    user.at["told"] = lambda: user.at.update(waiting=user.presses(signal.SIGINT))
    started = time.monotonic()
    assert user.leave() == ["told", "pressed", "over"] and time.monotonic() - started < 5


@pytest.mark.parametrize("gone", ["not a terminal", "broken", "closed", "missing"])
def test_ctrl_c_changes_nothing_when_the_user_could_not_be_told(leaver, gone):
    user = leaver(1.2)
    if gone == "broken":
        user.err.write = MagicMock(side_effect=OSError("no space left on device"))
    elif gone == "closed":
        user.err.isatty = user.err.write = MagicMock(side_effect=ValueError("I/O operation on closed file"))
    elif gone == "missing":
        user.session.real_err = None
    else:
        user.err.isatty = lambda: False
        user.err.write = lambda text: None
    user.at["waiting"] = lambda: user.at.update(waiting=lambda: user.at.update(waiting=user.presses(signal.SIGINT)))
    assert user.leave() == ["pressed", "saved", "over"]


def test_the_warning_goes_where_the_user_sees_it(leaver):
    user = leaver(0.9)
    user.err.isatty = lambda: False
    user.out.isatty = lambda: True
    user.out.write = lambda text: user.happens("told") if text.strip() else None
    user.err.write = lambda text: user.happens("written to a file")
    assert user.leave() == ["told", "saved", "over"]


def test_nobody_waits_forever_once_the_terminal_is_gone(leaver, monkeypatch):
    monkeypatch.setattr(leaving.wait_for_run, "__defaults__", (0.3,))
    user = leaver(20)
    user.at["told"] = lambda: setattr(user.session, "killed_at", time.monotonic())
    started = time.monotonic()
    assert user.leave() == ["told", "over"] and time.monotonic() - started < 5


@pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="Windows has no SIGHUP")
@pytest.mark.parametrize("name", ["SIGHUP", "SIGTERM"])
@pytest.mark.parametrize("when", ["printing", "waiting"])
def test_a_closed_terminal_or_a_kill_while_the_run_is_saved_loses_nothing(leaver, name, when):
    user = leaver(0.9)
    user.at[when] = user.presses(getattr(signal, name))
    assert user.leave() == ["pressed", "told", "saved", "over"] and user.session.killed_at


def test_a_second_kill_leaves(leaver):
    user = leaver(20)
    user.at["printing"] = user.presses(signal.SIGTERM)
    user.at["told"] = user.presses(signal.SIGTERM)
    with pytest.raises(SystemExit):
        user.leave()


def test_a_run_that_could_not_start_is_not_waited_for(app_session):
    session, _history = app_session
    session.worker = threading.Thread(target=lambda: None)
    leaving.wait_for_run(session, MagicMock())


def test_a_terminal_that_is_gone_never_cuts_the_run_short(leaver):
    user = leaver(0.8)

    def gone():
        raise OSError("gone")

    user.at["printing"] = gone
    assert user.leave() == ["told", "saved", "over"]
