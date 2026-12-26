"""Earlier runs in a session: listed, shown again, taken up."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..cli import runs
from ..engines.messages import MessageStore
from ..runs import context, records
from ..runs.session import run_output_dir, run_sdk
from ..runs.usage import recorded_cost, usage_tokens
from .describe import short_name
from .ledger import LedgerUI
from .view import run_summary
from .words import host_in, run_durations, user_words

if TYPE_CHECKING:
    from .app import Session

HISTORY_RUNS = 20


class PastRuns:
    """Lists earlier runs and opens them in the session."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def pick_run(
        self,
        cmd: str,
        title: str,
        then: Callable[[str], None],
        keep: Callable[[dict[str, Any]], bool] | None = None,
        empty: str = "no runs yet",
        current: str | None = None,
    ) -> None:
        with self.session.bridge.turn:
            closing = self.session.st.running and self.session.bridge.stopping
            # A run wrapping up records its cost last: the list waits for it rather than show the cost before,
            # unless a conversation or a prompt already waits for that.
            if closing and self.session.after_run is None and not self.session.st.queue and not self.session.undelivered:
                self.session.after_run = lambda: self.pick_run(cmd, title, then, keep, empty, current)
                return
        runs = context.session_manager.get_history(limit=len(context.session_manager.history))
        runs = [r for r in runs if keep is None or keep(r)][:HISTORY_RUNS]
        if not runs:
            self.session.view.command(cmd)
            self.session.view.notice(empty)
            return
        items = [(r["run_id"], r["run_id"], run_summary(r)) for r in runs]
        self.session.menus.open_picker(title, items, current, lambda value: then(value) if value else None)

    def show_run(self, run_id: str) -> None:
        run = context.session_manager.get_run(run_id)
        self.session.view.command("/history", run_id)
        if run is None:
            self.session.view.notice(f"no run {run_id}")
            return
        self.session.view.run_details(run)
        actions = [("resume", "resume", "continue its conversation")] if records.resumable(run) else []
        actions += [("engineer", "re-engineer", "write its client again from the capture"), ("", "back", "")]

        def act(value: str | None) -> None:
            if value == "resume":
                self.resume(run_id)
            elif value == "engineer":
                self.reengineer(run_id)

        self.session.menus.open_picker(f"run {run_id}", actions, None, act)
        self.session.invalidate()

    def resume(self, run_id: str) -> None:
        """Reopen a past run's SDK session; the next message in the bar continues its conversation."""
        run = context.session_manager.get_run(run_id)
        self.session.view.command("/resume", run_id)
        if run is None:
            self.session.view.notice(f"no run {run_id}")
        elif records.resumable(run):
            self.switch(lambda: self.reopen(run_id, run))
        else:
            # Its conversation can still be read; there is just no session to continue it in.

            def show() -> None:
                if not self.replay(run_id, run):
                    self.session.view.run_details(run)
                self.session.view.notice(f"run {run_id} saved no session, so it cannot continue · /history re-engineers it")
                self.session.invalidate()

            self.switch(show, keep_open=True)
        self.session.invalidate()

    def switch(self, then: Callable[[], None], keep_open: bool = False) -> None:
        """Leaves the open conversation for another, once it has closed: their last and first lines would interleave.
        ``keep_open`` lets one that waits for a message go on instead."""
        session, st = self.session, self.session.st
        with session.bridge.turn:
            at_work = st.busy and not session.bridge.stopping
            if (st.waiting and not keep_open) or st.opening:
                session.end_run()
            messages: list[str] = []
            if not at_work:
                messages, st.queue = st.queue, []
            closing = st.running and not at_work
            if closing:
                session.after_run = then
        if at_work:
            session.view.notice("a run is in progress · esc stops it")
            return
        session.give_back(messages, "written before you picked this run")
        if not closing:
            then()

    def reopen(self, run_id: str, run: dict[str, Any]) -> None:
        st = self.session.st
        if not self.replay(run_id, run):
            self.session.view.run_details(run)
        self.session.view.gap()
        st.host, st.client_name = host_in(str(run.get("prompt") or "")), ""
        st.started, st.running, st.reopening = time.time(), True, True
        self.session.continuing = True
        self.session.work(lambda: runs.resume_run(run_id, **self.session.limits))
        self.session.invalidate()

    def replay(self, run_id: str, run: dict[str, Any]) -> bool:
        """Draws a run's saved conversation the way it looked live, so a resumed one picks up in view."""
        try:
            messages = MessageStore(run_id, run_output_dir(run)).load()
        except (OSError, ValueError):  # an unreadable log, or a folder on a drive that is gone: the run's details stand in
            messages = []
        if not messages:
            return False
        st, b, ui = self.session.st, self.session.bridge, LedgerUI(self.session.bridge)
        saved = (st.step, st.tokens, st.run_cost, st.started, st.run_model, st.run_sdk, st.run_effort, st.kind, st.verb, st.host, st.client_name)
        # A conversation that waits for a follow-up keeps its own client card and folder.
        bridge_saved = (b.verified, b.workspace, b.pending_card, b.plan, b.plan_calls, b.plan_made, b.plan_changed, b.plan_shown)
        b.verified, b.pending_card = False, None
        b.reset_plan()
        # The client card reads the run's own numbers, not this session's; each result sets them as they were then.
        usage, session = run.get("usage") or {}, run.get("sdk_session") or {}
        st.step, st.tokens, st.run_cost = 0, usage_tokens(usage), recorded_cost(usage) or 0.0
        st.run_model, st.run_sdk, st.run_effort = session.get("model") or run.get("model"), run_sdk(run), session.get("effort")
        script = (run.get("paths") or {}).get("script_path")
        b.workspace = (Path(script).parent, None) if script else None
        # Older logs kept no tool results; there the agent's report of a working client stands for its confirmation.
        logged_results = any(msg.get("type") == "tool_result" for msg in messages)
        worked, since = run_durations(messages), 0.0
        try:
            for i, msg in enumerate(messages):
                kind, content = msg.get("type"), msg.get("content")
                # Older logs do not mark it, but a fresh run's first prompt is the engine's brief.
                if kind == "prompt" and (msg.get("opening") or re.search(r"<mission>|<user_prompt>", str(content or ""))):
                    # An engine run starts here, as live: its clock starts over, and its card waits for its own verification.
                    b.flush_card()
                    since, b.verified = worked[i], False
                st.started = time.time() - (worked[i] - since)
                if kind == "prompt":
                    b.flush_card()
                    self.session.view.user(user_words(content))
                elif kind == "tool_start" and isinstance(content, dict):
                    name = str(content.get("name", ""))
                    ui.tool_start(name, content.get("input") or {}, call_id=content.get("call_id"))
                    if not logged_results and short_name(name) == "report_client_verified":
                        ui.tool_result(name)
                elif kind == "tool_result" and isinstance(content, dict):
                    ui.tool_result(str(content.get("name", "")), bool(content.get("is_error")), content.get("output"), call_id=content.get("call_id"))
                elif kind == "thinking":
                    ui.thinking(str(content or ""))
                    self.session.view.flush_live()  # past messages appear whole, not typed out
                elif kind == "todos" and isinstance(content, list):
                    ui.todo_updated(content)
                elif kind == "error":
                    b.flush_card()
                    self.session.view.error(str(content))
                elif kind == "result" and isinstance(content, dict) and content.get("script_path"):
                    if isinstance(content.get("usage"), dict):
                        st.tokens, st.run_cost = usage_tokens(content["usage"]), recorded_cost(content["usage"]) or st.run_cost
                    st.run_model = content.get("model") or session.get("model") or run.get("model")
                    ui.success(str(content["script_path"]))
                    b.flush_card()  # drawn now, with the numbers of its own moment
            b.flush_card()
        finally:
            st.step, st.tokens, st.run_cost, st.started, st.run_model, st.run_sdk, st.run_effort, st.kind, st.verb, st.host, st.client_name = saved
            b.verified, b.workspace, b.pending_card, b.plan, b.plan_calls, b.plan_made, b.plan_changed, b.plan_shown = bridge_saved
        return True

    def reengineer(self, run_id: str) -> None:
        with self.session.bridge.turn:
            if free := not (self.session.st.running or self.session.st.waiting):
                self.session.view.command("re-engineer", run_id)
                self.session.start(run_id, mode="engineer", echo=False)
        if not free:
            self.session.view.notice("a run is open · /new ends it first")
