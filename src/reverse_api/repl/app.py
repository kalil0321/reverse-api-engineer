"""The interactive CLI: a full-screen session with the conversation above an input bar fixed to the bottom.

Every run streams into the conversation through the bridge: agent, engineer and manual capture,
on every SDK. A run works in a worker thread; the app's own thread draws.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import signal
import sys
import threading
import time
import warnings
from collections.abc import Callable
from concurrent.futures import Future
from typing import IO, Any, cast

import click
from prompt_toolkit.application import Application, run_in_terminal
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
from .style import DIM, THEME, width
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
        self.app: Application | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.real_out, self.real_err = sys.stdout, sys.stderr
        self.after_run: Callable[[], None] | None = None  # what starts once the open run has wrapped up
        self.first: tuple[str, Callable[[], Any]] | None = None  # a run a subcommand handed over
        # Per mode, how a subcommand's options (--headless, --output-dir...) start each prompt: runner(prompt, model),
        # and in engineer mode runner(prompt, model, target run).
        self.runners: dict[str, Callable[..., Any]] = {}
        # What every run of the session is held to, whatever its mode: --max-cost.
        self.limits: dict[str, Any] = {}
        self.worker: threading.Thread | None = None
        self.update_checked = False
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
        open_target(target, context.config_manager.get("editor"))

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
        at_work = st.busy and not self.bridge.stopping
        if cmd not in PICKER_COMMANDS | {"/exit"} and (cmd != "/new" or at_work):
            view.command(cmd, arg)
        if cmd == "/exit":
            self.quit()
        elif cmd == "/new":
            self.after_run = None  # a /resume asked for while a run wrapped up no longer applies
            if at_work:
                view.notice("a run is in progress · esc stops it")
            else:
                if st.waiting or st.opening:
                    self.end_run()
                if st.running:
                    st.leaving = True
                    self.after_run = self.clean_page  # again, for what the run says as it closes
                self.clean_page()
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
            self.show_output()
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
        if st.running:
            st.queue.append(text)
        elif st.waiting:
            self.view.user(text)
            self.bridge.follow_ups.put(text)
        else:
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
                    self.view.notice(message)
                    self.invalidate()

            threading.Thread(target=check, name="rae-update-check", daemon=True).start()

    def work(self, fn: Callable[[], Any]) -> None:
        """Run an engine in a worker thread; its UI calls stream into the conversation through the bridge."""
        self.bridge.failed = False

        def target() -> None:
            result: Any = None
            try:
                result = fn()
            except (asyncio.CancelledError, KeyboardInterrupt):
                result = {"error": "interrupted"}
            except BaseException as exc:  # noqa: BLE001  # the engine thread must never take the app down
                self.view.error(str(exc) or type(exc).__name__)
            finally:
                self.finish(result)

        self.worker = threading.Thread(target=target, name="rae-run", daemon=True)
        self.worker.start()

    def end_run(self) -> None:
        """End a run that waits for a message. It stays busy until its worker has wrapped up,
        so a prompt sent meanwhile is queued for after it instead of racing its cleanup."""
        st = self.st
        st.waiting, st.reopening, st.running, st.verb, st.kind = False, False, True, "wrapping up", "other"
        self.bridge.stopping = True
        self.bridge.follow_ups.put(None)

    def finish(self, result: Any) -> None:
        st = self.st
        # A stream cut short never closes its live message; settle it so nothing stays hidden behind it.
        self.view.flush_live()
        self.bridge.flush_card()
        if st.picker is not None and st.picker.question:
            st.picker = None
        st.question = None
        if isinstance(result, dict) and result.get("error") and not result.get("error_reported"):
            if result["error"] in ("interrupted", "Agent analysis cancelled."):
                self.view.interrupted()
            elif not self.bridge.failed:
                self.view.error(str(result["error"]))
        self.bridge.task, self.bridge.stopping = None, False
        while not self.bridge.follow_ups.empty():
            self.bridge.follow_ups.get_nowait()
        st.run_model = st.run_sdk = st.run_effort = None
        st.waiting = st.reopening = st.leaving = False
        after, self.after_run = self.after_run, None
        if after is not None:
            # A run asked for while this one wrapped up, such as /resume; it takes the queued prompts as its messages.

            def start_after() -> None:
                st.running = False  # on the app's thread, like start_next below
                after()
                if not st.running and st.queue:
                    # It started no run, such as a replay of a run without a session: queued prompts go on as usual.
                    self.start(st.queue.pop(0))

            self.call_soon(start_after)
            self.invalidate()
            return
        # Take the queued prompt before going idle: a prompt typed in between would otherwise start
        # its own run alongside it.
        nxt = st.queue.pop(0) if st.queue else None
        if nxt is None:
            st.running = False
        else:

            def start_next() -> None:
                st.running = False  # on the app's thread, so nothing can slip in before the queued prompt
                self.start(nxt)

            self.call_soon(start_next)
        self.invalidate()

    def stop(self) -> None:
        st = self.st
        if st.running and self.bridge.stopping:
            # Already on its way out: stopping it again would cut its cleanup short. Nothing queued starts after it.
            st.queue.clear()
            self.after_run = None
            self.view.notice("still wrapping up · it ends as soon as its cleanup does")
            return
        if st.running:
            st.queue.clear()
            if not self.bridge.cancel():
                self.view.notice("this run cannot be stopped from here")
        elif st.waiting:
            self.end_run()

    def interrupt(self) -> None:
        """ctrl+c: stop the run, then leave; with no run, clear the bar, then leave."""
        st = self.st
        if st.running and self.bridge.stopping:
            self.quit()  # quitting waits for the run's cleanup instead of cutting it short
        elif st.running or st.waiting:
            self.stop()
        elif self.buf.text:
            self.buf.reset()
        else:
            self.quit()

    def clean_page(self) -> None:
        st = self.st
        self.view.flush_live()
        self.transcript.clear()
        self.screen.selection = None
        st.scroll, st.folded, st.cost, st.tokens, st.step = 0, False, 0.0, 0, 0
        st.last_client, st.client_name, st.host, st.run_id = None, "", "", None
        self.bridge.cost_base = 0.0

    def show_output(self) -> None:
        items = list(self.transcript.full)

        def page() -> None:
            buf = io.StringIO()
            console = Console(file=buf, force_terminal=True, color_system="truecolor", width=width(), highlight=False, theme=THEME)
            for item in items:
                console.print(Text.from_ansi(item.text) if isinstance(item, Raw) else item)
            sys.stdout = self.real_out
            try:
                click.echo_via_pager(buf.getvalue())  # click turns on less -R itself unless LESS says otherwise
            finally:
                sys.stdout = cast(IO[str], self.capture)

        asyncio.ensure_future(run_in_terminal(page))

    def wait_for_run(self, timeout: float = 60) -> None:
        """After quitting: let a stopped run close its SDK session, sync its files and save its history."""
        worker = self.worker
        if worker is not None and worker.is_alive():
            print(" stopping the run…", file=self.real_err, flush=True)
            with contextlib.suppress(KeyboardInterrupt):  # another ctrl+c: stop waiting, the transcript still prints
                worker.join(timeout)

    def quit(self) -> None:
        self.st.queue.clear()  # nothing new starts on the way out
        self.after_run = None
        if self.st.running:
            self.bridge.cancel()
        if self.st.waiting:
            self.bridge.follow_ups.put(None)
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
            activate(None)

    def print_transcript(self) -> None:
        """Leave the session in the terminal's history, like a normal command's output."""
        self.view.flush_live()
        console = Console(force_terminal=sys.stdout.isatty(), highlight=False, theme=THEME)
        for line in self.view.header_text():
            console.print(line)
        for item in self.transcript.items:
            renderable: RenderableType = Text.from_ansi(item.text) if isinstance(item, Raw) else item
            console.print(renderable)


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
    try:
        asyncio.run(session.run())
    except KeyboardInterrupt:
        pass
    # The loop's handlers went with it; another kill while the run wraps up still exits normally, so atexit runs.
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), exit_on_signal)
    session.wait_for_run()
    session.print_transcript()


def exit_on_signal(signum: int, _frame: Any) -> None:
    raise SystemExit(128 + signum)

