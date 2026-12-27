"""The interactive CLI: a full-screen session with the conversation above an input bar fixed to the bottom.

Every run streams into the conversation through the bridge: agent, engineer and manual capture,
on every SDK. A run works in a worker thread; the app's own thread draws.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
import sys
import threading
import time
import warnings
from collections.abc import Callable
from concurrent.futures import Future
from typing import IO, Any, cast

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.history import InMemoryHistory
from rich.console import Console, RenderableType
from rich.text import Text

from ..engines import models as model_choices
from ..runs import capture, context, engineering, records
from . import settings
from .ledger import Bridge, activate
from .menus import ALIASES, COMMANDS, EFFORT_NOTES, MODES, PICKER_COMMANDS, Menus
from .opening import open_target
from .past import PastRuns
from .preferences import Preferences
from .screen import KEYS, Screen
from .state import Picker, SessionState
from .style import DIM, THEME
from .transcript import (
    Raw,
    Transcript,
    TranscriptWriter,
)
from .view import LedgerView
from .words import host_in


class Session:
    def __init__(self) -> None:
        self.preferences = Preferences(self)
        self.past = PastRuns(self)
        self.screen = Screen(self)
        self.menus = Menus(self)
        sdk = context.config_manager.get("sdk", "claude")
        self.st = SessionState(
            sdk=sdk,
            model=model_choices.default_model_for_configured_sdk(sdk),
            effort=context.config_manager.get("claude_effort"),
            codex_effort=context.config_manager.get("codex_effort"),
        )
        self.transcript = Transcript(on_link=self.open)
        self.view = LedgerView(self.st, self.transcript)
        self.buf = Buffer(multiline=False, history=InMemoryHistory())
        self.bridge = Bridge(self.view, self.invalidate, self.ask_user)
        self.bridge.report = self.report
        self.app: Application | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.real_out, self.real_err = sys.stdout, sys.stderr
        self.after_run: Callable[[], None] | None = None  # what starts once the open run has wrapped up
        self.continuing = False  # the open conversation is a past one
        self.undelivered: list[str] = []  # written for a conversation that failed: no runs of their own
        self.late: list[str] = []  # errors of a run /new left
        self.first: tuple[str, Callable[[], Any]] | None = None  # a run a subcommand handed over
        # Per mode, how a subcommand's options (--headless, --output-dir...) start each prompt: runner(prompt, model),
        # and in engineer mode runner(prompt, model, target run).
        self.runners: dict[str, Callable[..., Any]] = {}
        # What every run of the session is held to, whatever its mode: --max-cost.
        self.limits: dict[str, Any] = {}
        self.worker: threading.Thread | None = None
        self.update_checked = False
        self.left_at: float | None = None  # when the user asked to leave
        self.printed: int | None = None  # how much of the transcript the terminal has, once the user left
        self.buf.on_text_changed += self.menus.reset_palette
        self.buf.on_text_changed += self.screen.drop_selection
        # Stray prints read as notices: dim and indented like the rest of the ledger.
        self.capture = TranscriptWriter(self._captured, plain_style=f"fg:{DIM}", indent="   ")

    # plumbing

    def invalidate(self) -> None:
        if self.app is not None:
            self.app.invalidate()

    def open(self, target: str) -> None:
        """A clicked link, or /open: read at each click, so a changed setting counts at once."""
        if not open_target(target, context.config_manager.get("editor")):
            self.view.notice(f"this link cannot be opened from here · {target}")
            self.invalidate()

    def _captured(self, raw: Raw) -> None:
        self.view.out(raw)
        self.invalidate()

    def call_soon(self, fn: Callable[[], None]) -> None:
        if self.loop is not None:
            try:
                self.loop.call_soon_threadsafe(fn)
            except RuntimeError:
                pass  # between two stretches of full screen the loop is closed; nothing to redraw

    def ask_user(self, spec: dict[str, Any]) -> Future:
        """Show an agent question in the bar; the future resolves with the answer, or an empty string if skipped."""
        fut: Future = Future()

        def show() -> None:
            if fut.done():
                return  # the run was stopped before the question reached the bar
            options = spec.get("options") or []
            if options:
                items = [(label, label, desc) for label, desc in options] + [("", "something else", "type your own answer")]

                def picked(value: str | None) -> None:
                    if value == "":
                        if not fut.done():
                            self.st.question = fut
                    elif not fut.done():
                        fut.set_result(value or "")

                multi = bool(spec.get("multi"))
                title = str(spec.get("question", "")) + (" · space picks several, enter sends" if multi else "")
                self.st.picker = Picker(title, items, None, picked, question=True, multi=multi)
            else:
                self.st.question = fut
            self.invalidate()

        self.call_soon(show)
        return fut

    # commands

    def run_command(self, text: str) -> None:
        cmd, _, arg = text.partition(" ")
        cmd, arg = cmd.lower(), arg.strip()
        cmd = ALIASES.get(cmd, cmd)
        st, view = self.st, self.view
        if cmd not in PICKER_COMMANDS | {"/exit", "/new"}:
            view.command(cmd, arg)
        if cmd == "/exit":
            self.quit()
        elif cmd == "/new":
            self.new_page()
        elif cmd == "/help":
            view.help(MODES, COMMANDS, KEYS)
        elif cmd == "/model":
            if st.sdk != "claude":
                view.command(cmd)
                view.notice(f"the {st.sdk} model is set in /settings")
            else:
                from ..ui.terminal import get_model_choices

                current = st.model
                items = settings.choices("claude_code_model", get_model_choices(), current)
                self.menus.open_picker("choose a model", items, current, self.menus.set_model)
        elif cmd == "/effort" and st.sdk == "codex":
            self.preferences.pick_codex_effort()
        elif cmd == "/effort" and not st.has_effort:
            view.command(cmd)
            view.notice(st.no_effort_reason)
        elif cmd == "/effort":
            self.menus.open_picker("how hard the agent thinks", [(e, e, EFFORT_NOTES[e]) for e in st.efforts], st.effort_label, self.menus.set_effort)
        elif cmd == "/mode":
            self.menus.open_picker("choose a mode", [(m, m, d) for m, d in MODES.items()], st.mode, self.menus.set_mode)
        elif cmd == "/engineer":
            if arg:
                self.menus.choose_target(arg)
            else:
                current = st.engineer_target[0] if st.engineer_target else None
                self.past.pick_run(
                    cmd, "engineer which run", self.menus.choose_target, keep=engineering.has_capture, empty=engineering.NO_CAPTURE, current=current
                )
        elif cmd == "/output":
            self.screen.show_output()
        elif cmd == "/open":
            if st.last_client:
                self.open(str(st.last_client))
            else:
                view.notice("no client yet")
        elif cmd == "/settings":
            self.preferences.open_settings()
        elif cmd == "/history":
            self.past.pick_run(cmd, "past runs", self.past.show_run)
        elif cmd == "/resume":
            if arg:
                self.past.resume(arg)
            else:
                empty = "no run can be resumed yet · runs from now on can"
                self.past.pick_run(cmd, "resume a run", self.past.resume, keep=records.resumable, empty=empty)
        else:
            view.notice(f"unknown command {cmd} · / lists them")
        self.invalidate()

    # settings

    # past runs

    # runs

    def submit(self, text: str) -> None:
        st = self.st
        if isinstance(st.question, Future):
            fut, st.question = st.question, None
            if not fut.done():
                fut.set_result(text)
            return
        if not text:
            return
        if text.startswith("/"):
            self.run_command(text)
            return
        st.scroll = 0
        with self.bridge.turn:
            running, waiting = st.running, st.waiting
            if running:
                st.queue.append(text)
            elif waiting:  # the next message queues behind this one
                st.running, st.waiting = True, False
        if waiting:
            self.view.user(text)
            self.bridge.follow_ups.put(text)
        elif not running:
            self.start(text)
        self.invalidate()

    def start(self, prompt: str, mode: str | None = None, echo: bool = True) -> None:
        mode = mode or self.st.mode
        model = self.st.model if self.st.sdk == "claude" else None
        run: Callable[[], Any]
        runner = self.runners.get(mode)
        target = self.st.engineer_target[0] if self.st.engineer_target else None
        if runner is not None:
            run = (lambda: runner(prompt, model, target)) if mode == "engineer" else (lambda: runner(prompt, model))
        elif mode == "manual":
            run = lambda: capture.run_manual_capture(prompt=prompt, url=None, reverse_engineer=True, model=model, **self.limits)  # noqa: E731
        elif mode == "engineer":
            run = lambda: engineering.engineer_from_prompt(prompt, model, run_id=target, **self.limits)  # noqa: E731
        else:
            run = lambda: capture.run_agent_capture(prompt=prompt, model=model, **self.limits)  # noqa: E731
        self.launch(prompt, run, mode, echo)

    def launch(self, prompt: str, run: Callable[[], Any], mode: str | None = None, echo: bool = True) -> None:
        """Start a run in the session; its engine's UI calls stream into the conversation."""
        st = self.st
        mode = mode or st.mode
        # The new run's id comes with its header; until then the status row names none.
        st.host, st.client_name, st.run_id = host_in(prompt), "", None
        if echo:
            self.view.user(prompt)
        # Manual capture first waits for the user to browse; the engine takes over the verb when it starts.
        self.continuing = False
        st.started, st.running, st.verb, st.kind = time.time(), True, "recording" if mode == "manual" else "starting", "other"
        self.work(run)

    def start_first(self) -> None:
        """Once the app is up: the run a subcommand handed over, and the check for a newer rae."""
        if self.first is not None:
            (prompt, run), self.first = self.first, None
            self.launch(prompt, run)
        if not self.update_checked:
            self.update_checked = True

            def check() -> None:
                from .updates import check_for_updates

                message = check_for_updates()
                if message:
                    self.call_soon(lambda: self.view.notice(message))
                    self.invalidate()

            threading.Thread(target=check, name="rae-update-check", daemon=True).start()

    def work(self, fn: Callable[[], Any]) -> None:
        """Run an engine in a worker thread; its UI calls stream into the conversation through the bridge."""
        self.bridge.failed = self.bridge.stopping = self.bridge.talking = False
        self.st.unanswered = ""
        while not self.bridge.follow_ups.empty():
            self.bridge.follow_ups.get_nowait()

        def target() -> None:
            result: Any = None
            try:
                result = fn()
            except (asyncio.CancelledError, KeyboardInterrupt):
                result = {"error": "interrupted"}
            except BaseException as exc:  # noqa: BLE001  # the engine thread must never take the app down
                self.report(str(exc) or type(exc).__name__)
            finally:
                self.finish(result)

        self.worker = threading.Thread(target=target, name="rae-run", daemon=True)
        self.worker.start()

    def report(self, error: str) -> None:
        """What went wrong in a run. It is shown even when /new left that run: a capture may be lost."""
        with self.bridge.turn:  # /new does not come in between
            left = self.st.leaving
            if not left:
                self.view.error(error)
        if left:
            self.late.append(f"the run you left: {error}")
            self.call_soon(self.tell_late)

    def tell_late(self) -> None:
        while self.late:
            self.view.error(self.late.pop(0))

    def end_run(self) -> None:
        """End a run that waits for a message, or that is still opening. It stays busy until its worker has wrapped
        up, so a prompt sent meanwhile is queued for after it instead of racing its cleanup."""
        st = self.st
        if st.waiting:
            self.bridge.follow_ups.put(None)
        else:
            self.bridge.cancel()
        st.waiting, st.reopening, st.running, st.verb, st.kind = False, False, True, "wrapping up", "other"
        self.bridge.stopping = True

    def finish(self, result: Any) -> None:
        st = self.st
        # A stream cut short never closes its live message; settle it so nothing stays hidden behind it.
        self.view.flush_live()
        self.bridge.flush_card()
        if st.picker is not None and st.picker.question:
            st.picker = None
        st.question = None
        # What a run /new left has said of its error was not shown.
        if isinstance(result, dict) and result.get("error") and (st.leaving or not result.get("error_reported")):
            if result["error"] in ("interrupted", "Agent analysis cancelled."):
                if not (self.continuing and self.after_run):  # left for another one while it opened
                    self.view.interrupted(kept=result.get("kept", True))
            elif st.leaving or not self.bridge.failed:
                self.report(str(result["error"]))
        with self.bridge.turn:
            self.bridge.task = None
            while not self.bridge.follow_ups.empty():
                self.bridge.follow_ups.get_nowait()
            st.waiting = False
            # An engine that fails after a good turn still gives that turn's result.
            failed = self.bridge.failed or not isinstance(result, dict) or bool(result.get("error"))
            if (self.continuing or self.bridge.talking) and failed and not self.bridge.stopping:
                self.undelivered, st.queue = [text for text in (st.unanswered, *st.queue) if text], []
            st.unanswered = ""
            if self.after_run is None and not st.queue and not self.undelivered:
                self.settle()
            else:
                # What comes next starts on the app's thread. Until then the session is busy: a prompt is queued,
                # and esc still drops all of it.
                self.bridge.stopping = True
                self.call_soon(self.start_next)
        self.invalidate()

    def settle(self) -> None:
        """No run is open any more."""
        st = self.st
        st.run_model = st.run_sdk = st.run_effort = None
        if st.leaving:
            self.forget_run()
        self.continuing = False
        st.running = st.reopening = st.leaving = self.bridge.stopping = False

    def start_next(self) -> None:
        """What was asked for while a run wrapped up: a /resume, which takes the queued prompts as its messages, or a prompt."""
        st = self.st
        with self.bridge.turn:
            after, self.after_run = self.after_run, None
            undelivered, self.undelivered = self.undelivered, []
            if undelivered and after is None:  # what was typed since is for the same conversation
                undelivered, self.st.queue = undelivered + self.st.queue, []
            self.settle()
        self.give_back(undelivered, "the session could not go on")
        if after is not None:
            after()
        if not st.running and st.queue:
            self.start(st.queue.pop(0))
        self.invalidate()

    def give_back(self, messages: list[str], why: str) -> None:
        """Queued messages go back to the user: they were written for another conversation than the next one."""
        if not messages:
            return
        if self.buf.text or self.st.picker is not None or len(messages) > 1:  # a picker reads the bar too
            self.view.notice(f"{why} · not sent, ↑ brings back: {' · '.join(messages)}")
        else:
            self.buf.text = messages[0]
            self.buf.cursor_position = len(self.buf.text)
            self.view.notice(f"{why} · your message is back in the bar")

    def stop(self) -> None:
        st, stopped = self.st, True
        with self.bridge.turn:
            closing = st.running and self.bridge.stopping
            if closing:
                # Stopping it again would cut its cleanup short. Nothing queued starts after it.
                st.queue.clear()
                self.undelivered.clear()
                self.after_run = None
            elif st.waiting:
                self.end_run()
            elif st.running:
                st.queue.clear()
                stopped = self.bridge.cancel()
                st.reopening = st.reopening and not stopped
        if closing:
            self.view.notice("still wrapping up · it ends as soon as its cleanup does")
        elif not stopped:
            self.view.notice("this run cannot be stopped from here")

    def interrupt(self) -> None:
        """ctrl+c: stop the agent, then leave; when it is not working, clear the bar, then leave."""
        st = self.st
        asked = bool(st.queue or self.undelivered)
        working = st.running and not (st.opening or st.leaving)
        if working and self.bridge.stopping and not asked:
            self.quit()  # quitting waits for the run's cleanup instead of cutting it short
        elif working or asked:
            self.stop()
        elif self.buf.text:
            self.buf.reset()
        else:
            self.quit()

    def new_page(self) -> None:
        """/new: a clean page at once. The conversation it leaves closes behind it, and writes nothing on the page."""
        st = self.st
        with self.bridge.turn:
            at_work = st.busy and not self.bridge.stopping
            if not at_work:
                if st.waiting or st.opening:
                    self.end_run()
                self.after_run, st.leaving = None, st.running
                st.queue.clear()
                self.undelivered.clear()
        if at_work:
            self.view.command("/new")
            self.view.notice("a run is in progress · esc stops it")
            return
        self.view.flush_live()
        self.transcript.clear()
        self.screen.selection = None
        st.scroll = 0
        self.forget_run()

    def forget_run(self) -> None:
        st = self.st
        st.folded, st.run_model, st.run_sdk, st.run_effort = False, None, None, None
        st.cost, st.tokens, st.step, self.bridge.cost_base = 0.0, 0, 0, 0.0
        st.last_client, st.client_name, st.host, st.run_id = None, "", "", None

    def wait_for_run(self, timeout: float = 60, told: Callable[[], Any] = lambda: None) -> None:
        """After quitting: let a stopped run close its SDK session, sync its files and save its history. ``told`` is
        called once the user knows what ctrl+c would lose: from then on it stops the wait."""
        worker = self.worker
        if worker is None:
            return
        now = time.monotonic()
        worker.join(max(0.0, min(timeout, (self.left_at or now) + 0.5 - now)))
        if not worker.is_alive():
            return
        with contextlib.suppress(OSError, UnicodeError):  # a closed terminal does not cut the run short
            print(" saving the run… ctrl+c leaves now and can lose it", file=self.real_err, flush=True)
        with contextlib.suppress(KeyboardInterrupt):  # the transcript still prints
            told()
            worker.join(timeout)

    def end_worker(self) -> None:
        """Asks the open run to end, whatever it is doing. Asked again, it leaves the run's cleanup alone."""
        self.left_at = self.left_at or time.monotonic()
        with self.bridge.turn:
            self.st.queue.clear()  # nothing new starts on the way out
            self.after_run = None
            if self.st.running:
                self.bridge.cancel()
            if self.st.run_open:
                self.bridge.stopping = True
                self.bridge.follow_ups.put(None)  # also when it is not said to wait: a message may never have reached it

    def quit(self) -> None:
        self.end_worker()
        if self.app is not None:
            self.app.exit()

    # layout

    # lifecycle

    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.app = self.screen.build()
        activate(self.bridge)
        # A kill or a closed terminal quits like ctrl+d: the run stops (a manual capture saves its HAR, an OpenCode
        # run aborts its session), then run_session waits for its worker and exits normally.
        for name in ("SIGTERM", "SIGHUP"):
            if hasattr(signal, name):
                with contextlib.suppress(NotImplementedError, RuntimeError):
                    self.loop.add_signal_handler(getattr(signal, name), self.quit)
        sys.stdout = sys.stderr = cast(IO[str], self.capture)
        # The SDK warns once that bypassPermissions shadows can_use_tool; it is not for the user.
        warnings.filterwarnings("ignore", message=".*can_use_tool.*")
        try:
            await self.app.run_async(pre_run=self.start_first)
        finally:
            sys.stdout, sys.stderr = self.real_out, self.real_err

    def print_transcript(self, over: bool = True) -> None:
        """Leave the session in the terminal's history, like a normal command's output. Again: what came since.
        Until it is ``over``, a message still being written is left for the next time."""
        self.tell_late()
        if over:
            self.view.flush_live()
        console = Console(force_terminal=sys.stdout.isatty(), highlight=False, theme=THEME)
        if self.printed is None:
            self.printed = 0
            for line in self.view.header_text():
                console.print(line)
        for item in self.transcript.items[self.printed :]:
            renderable: RenderableType = Text.from_ansi(item.text) if isinstance(item, Raw) else item
            console.print(renderable)
            self.printed += 1
