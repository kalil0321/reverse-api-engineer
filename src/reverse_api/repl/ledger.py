"""What the engines talk to while the full-screen session is open: their UI calls become ledger entries.

Engines run in a worker thread; everything here only appends to the transcript or waits on
thread-safe queues, and asks the app to redraw.
"""

from __future__ import annotations

import asyncio
import json
import queue
import re
import threading
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import IO, Any, cast
from urllib.parse import urlparse

from rich.console import Console

from ..engines.claude.options import predates_effort
from ..runs.usage import usage_tokens
from ..ui.inputs import types_text
from .bar import KIND_VERB
from .code import language_for
from .describe import HIDDEN_TOOLS, LOOK_TOOLS, PLAN_TOOLS, TASK_TOOLS, describe, short_name
from .state import default_effort
from .style import THEME, width
from .transcript import Raw, TranscriptWriter
from .view import LedgerView

QUIET_RESULTS = {"Write", "Edit", "MultiEdit", "report_client_verified"}


class Bridge:
    """One per session: routes engine calls to the view and carries follow-ups, questions and cancellation."""

    def __init__(self, view: LedgerView, invalidate: Callable[[], None], ask_user: Callable[[dict[str, Any]], Future]) -> None:
        self.view = view
        self.st = view.st
        self.invalidate = invalidate
        self.ask_user = ask_user
        self.follow_ups: queue.Queue[str | None] = queue.Queue()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.task: asyncio.Task | None = None
        self.pending_card: Path | None = None
        self.cost_base = 0.0
        self.verified = False  # the agent called report_client_verified in this run
        self.workspace: tuple[Path, Path | None] | None = None  # the run's folder and its synced copy
        self.stopping = False  # the run is already on its way out: stopped once, or ended while it waited
        self.turn = threading.RLock()  # whose turn it is, the user's or the agent's: the app and the run both change it
        self.failed = False  # the engine already said why the run failed
        self.talking = False  # the run took a message after its first prompt
        self.report: Callable[[str], None] = view.error  # an error to show even once /new left the run
        self.on_stop: Callable[[], None] | None = None  # how esc stops a stretch that has no asyncio task
        self.reset_plan()

    def ui(self) -> LedgerUI:
        return LedgerUI(self)

    def bind_task(self) -> None:
        """Remember the engine's task so esc can cancel it from the app's thread. A stop asked for earlier still holds."""
        with self.turn:
            try:
                self.loop, self.task = asyncio.get_running_loop(), asyncio.current_task()
            except RuntimeError:
                self.loop, self.task = None, None
            if self.stopping and self.task is not None:
                self.task.cancel()

    def cancel(self) -> bool:
        if self.on_stop is not None:
            # A stretch that is not an engine's task, such as manual capture's browser, stops its own way.
            stop, self.on_stop = self.on_stop, None
            self.stopping = True
            stop()
            return True
        if self.task is None:
            self.stopping = True  # bind_task does the rest
            return True
        if self.loop and self.task and not self.task.done():
            # Cancelling again would cut the SDK's cleanup short and leave its CLI process behind.
            if not self.stopping:
                self.stopping = True
                self.loop.call_soon_threadsafe(self.task.cancel)
            return True
        return False

    def stops_with(self, stop: Callable[[], None]) -> bool:
        """What esc does until this is cleared, for a stretch that is not an engine's task. False when the run is
        already stopped: the stretch is not to begin."""
        with self.turn:
            if self.stopping:
                return False
            self.on_stop = stop
            return True

    def reset_plan(self) -> None:
        self.plan: dict[str, dict[str, Any]] = {}  # the agent's tasks by id, in the order it made them
        # TaskCreate and TaskUpdate calls waiting for their result: (call id, tool, the new task's key or the task as it was)
        self.plan_calls: list[tuple[str | None, str, Any]] = []
        self.plan_made = 0  # TaskCreate calls so far, so each waiting task gets its own key
        self.plan_changed = False
        self.plan_shown: list[dict[str, Any]] | None = None

    def plan_call(self, name: str, call_id: str | None) -> Any:
        """The waiting call a result answers: the one with its id when the SDK gives ids, else the oldest of that tool."""
        same = [i for i, (cid, tool, _) in enumerate(self.plan_calls) if tool == name]
        exact = [i for i in same if call_id is not None and self.plan_calls[i][0] == call_id]
        if not (exact or same):
            return None
        return self.plan_calls.pop((exact or same)[0])[2]

    def plan_tool(self, name: str, args: dict[str, Any], call_id: str | None = None) -> bool:
        """Takes a todo, plan or task tool's call into the plan; False for any other tool."""
        if name in PLAN_TOOLS:
            items = args.get("todos") if isinstance(args.get("todos"), list) else args.get("plan")
            if isinstance(items, list):
                self.set_plan(items)
            return True
        if name == "TaskCreate":
            key, self.plan_made = f"new-{self.plan_made}", self.plan_made + 1
            subject = args.get("subject") or args.get("description") or "task"
            self.plan[key] = {"subject": subject, "activeForm": args.get("activeForm"), "status": "pending"}
            self.plan_calls.append((call_id, name, key))
            self.plan_changed = True
        elif name == "TaskUpdate":
            task_id = str(args.get("taskId"))
            before = self.plan.get(task_id)
            self.plan_calls.append((call_id, name, (task_id, dict(before) if before is not None else None)))
            if task_id in self.plan and args.get("status") == "deleted":
                self.plan.pop(task_id)
                self.plan_changed = True
            elif task_id in self.plan:
                self.plan[task_id].update({k: args[k] for k in ("status", "subject", "activeForm") if args.get(k)})
                self.plan_changed = True
        return name in TASK_TOOLS

    def plan_result(self, name: str, output: str, failed: bool = False, call_id: str | None = None) -> None:
        """TaskCreate's result names the task's id; TaskList's lists every task, so a resumed run catches up."""
        call = self.plan_call(name, call_id) if name in ("TaskCreate", "TaskUpdate") else None
        if name == "TaskCreate" and call is not None:
            key, found = call, re.search(r"#(\w+)", output)
            if failed:
                self.plan.pop(key, None)  # the task was never made
                self.plan_changed = True
            elif found and key in self.plan:
                self.plan = {(found.group(1) if k == key else k): v for k, v in self.plan.items()}
        elif name == "TaskUpdate" and call is not None:
            task_id, before = call
            if failed and before is not None:
                self.plan[task_id] = before  # back in its place, or at the end if the call had deleted it
                self.plan_changed = True
        elif name == "TaskList" and not failed:
            rows = re.findall(r"^#(\w+) \[([\w-]+)\] (.+)$", output, re.MULTILINE)
            if rows:
                known = self.plan
                self.plan = {i: {**known.get(i, {}), "subject": subject, "status": status} for i, status, subject in rows}
                self.plan_changed = True

    def set_plan(self, items: list[Any]) -> None:
        self.plan = {str(i): dict(item) for i, item in enumerate(items) if isinstance(item, dict)}
        self.plan_calls, self.plan_changed = [], True

    def flush_plan(self) -> None:
        """Shows the plan once a batch of changes is done, and only when it differs from the one shown."""
        if not self.plan_changed:
            return
        self.plan_changed = False
        items = [dict(task) for task in self.plan.values()]
        if items and items != self.plan_shown:
            self.plan_shown = items
            self.view.plan(items)
            self.invalidate()

    def docs_ready(self, path: Path) -> None:
        """A documentation run's result, which gets no client card."""
        self.flush_card()
        self.view.docs_ready(path)
        self.invalidate()

    def copied(self, folder: Path) -> None:
        """A finished run's copy in the working directory, where the user looks for it."""
        self.flush_card()
        self.view.copied(folder)
        self.invalidate()

    def flush_card(self) -> None:
        self.flush_plan()
        path, self.pending_card = self.pending_card, None
        if path is None:
            return
        try:
            source = path.read_text(encoding="utf-8")
        except OSError:
            return  # no file, no card: the run reported a path it never wrote
        self.view.card(path, source.count("\n") + 1 if source else 0, language_for(path))
        self.invalidate()

    async def follow_up(self) -> str | None:
        """The next message for this run: a queued one, or whatever the user types; None ends the run."""
        st = self.st
        self.flush_card()
        with self.turn:
            st.reopening = False
            if self.stopping:
                return None  # ended while its session was opening: what is queued since is for the next run
            text = st.queue.pop(0) if st.queue else None
            if text is None:
                st.running, st.waiting = False, True
        if text is not None:
            self.view.user(text)
        else:
            self.invalidate()
            text = await asyncio.get_running_loop().run_in_executor(None, self.follow_ups.get)
            st.waiting = False
            if text is None:
                st.running, st.verb, st.kind = True, "wrapping up", "other"  # until the app's finish() runs
                self.invalidate()
                return None
        self.failed = False  # an error shown in an earlier turn says nothing of how this one ends
        self.talking, st.unanswered = True, text
        st.running, st.verb, st.kind = True, "thinking", "other"
        self.invalidate()
        return text

    async def ask(self, questions: list[Any]) -> dict[str, str]:
        """Questions from the agent, answered through the input bar."""
        answers: dict[str, str] = {}
        for q in questions:
            get = q.get if isinstance(q, dict) else lambda key, default=None, q=q: getattr(q, key, default)
            text = str(get("question", "") or "")
            if not text:
                continue
            options = []
            for opt in get("options", []) or []:
                label = opt.get("label", "") if isinstance(opt, dict) else getattr(opt, "label", "")
                desc = opt.get("description", "") if isinstance(opt, dict) else getattr(opt, "description", "")
                if label:
                    options.append((str(label), str(desc or "")))
            self.view.question(text)
            self.invalidate()
            spec = {"question": text, "options": options, "multi": bool(get("multiSelect", False))}
            answer = await asyncio.wrap_future(self.ask_user(spec))
            answers[text] = answer or ""
            self.view.answer(answer or "skipped")
            self.invalidate()
        return answers


class LedgerUI:
    """Drop-in for ClaudeUI while the session is open."""

    shows_tool_results = True  # engines read tool results from user messages only for this UI

    def __init__(self, bridge: Bridge, verbose: bool = True) -> None:
        self.b = bridge
        self.view = bridge.view
        self.st = bridge.st
        self.verbose = verbose
        # Engines also print directly; that output joins the conversation as plain lines.
        writer = TranscriptWriter(self._printed)
        self.console = Console(file=cast(IO[str], writer), force_terminal=True, color_system="truecolor", width=width(), theme=THEME, highlight=False)

    def _printed(self, raw: Raw) -> None:
        self.view.out(raw)
        self.b.invalidate()

    def _changed(self) -> None:
        self.b.invalidate()

    def header(self, run_id: str, prompt: str, model: str | None = None, sdk: str | None = None, mode: str | None = None) -> None:
        self.b.bind_task()
        st = self.st
        if st.leaving:
            return  # /new came while the session opened: the page is no longer this run's
        st.run_id, st.step, st.tokens, st.run_cost = run_id, 0, 0, 0.0
        st.running, st.waiting, st.verb, st.kind = True, False, "starting", "other"
        self.b.cost_base = st.cost
        if mode == "engineer":
            # The run being engineered stays the target of engineer mode; a new agent capture hands it to the latest.
            st.engineer_target, st.engineer_chosen = (run_id, prompt), True
        elif mode == "agent":
            st.engineer_chosen = False
        self.b.verified, self.b.workspace = False, None
        self.b.reset_plan()
        # The run's own model and SDK; the selection in st.model stays for the next run.
        st.run_model, st.run_sdk = model or st.model, sdk or st.sdk
        claude = st.run_sdk == "claude" and not predates_effort(st.run_model)
        st.run_effort = (st.effort or default_effort(st.run_model)) if claude else st.codex_effort if st.run_sdk == "codex" else None
        self.view.run_line(run_id, mode, prompt)
        self._changed()

    def start_analysis(self) -> None:
        pass

    def tool_start(self, tool_name: str, tool_input: dict | Any, call_id: str | None = None) -> None:
        _ = call_id
        name = short_name(tool_name)
        args = tool_input if isinstance(tool_input, dict) else {}
        if isinstance(tool_input, str) and tool_input.strip().startswith("{"):
            try:
                parsed = json.loads(tool_input)
                args = parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                args = {}
        if self.b.plan_tool(name, args, call_id):
            self._changed()
            return  # its change shows with the next step, message or card, so a batch of them makes one plan
        self.b.flush_card()
        found = describe(name, args)
        if found is None:
            return
        verb, target, kind, url, path = found
        st = self.st
        st.kind = kind
        st.verb = "reading traffic" if verb in ("network", "request") else KIND_VERB.get(kind, "thinking")
        if url:
            try:
                st.host = urlparse(url).netloc or st.host
            except ValueError:
                pass  # a URL the agent got wrong, shown as it is
        self.view.step(verb, target, kind, path=Path(path) if path else None, url=url)
        content = args.get("content") if isinstance(args.get("content"), str) else args.get("file_text")
        if name == "Write" and isinstance(content, str) and path:
            st.client_name = Path(path).name
            self.view.code(content, language_for(path))
        elif name in ("Edit", "MultiEdit") and path:
            edits: list[Any] = args["edits"] if isinstance(args.get("edits"), list) else [args]
            for edit in edits[:3]:
                old = edit.get("old_string", edit.get("oldString")) if isinstance(edit, dict) else None
                new = edit.get("new_string", edit.get("newString")) if isinstance(edit, dict) else None
                if isinstance(old, str) and isinstance(new, str):
                    self.view.diff(old, new, language_for(path))
        self._changed()

    def tool_result(self, tool_name: str, is_error: bool = False, output: str | None = None, call_id: str | None = None) -> None:
        _ = call_id
        name = short_name(tool_name)
        if name in PLAN_TOOLS or name in TASK_TOOLS:
            self.b.plan_result(name, str(output or ""), failed=is_error, call_id=call_id)
            return
        if name in HIDDEN_TOOLS:
            return
        if name == "report_client_verified" and not is_error:
            if not self.b.verified and self.b.workspace:
                self.view.workspace(*self.b.workspace)
            self.b.verified = True  # the card promises a client that ran, so only a confirmed report counts
        text = str(output or "").strip()
        lines = text.splitlines()
        if types_text(name):  # Playwright answers with the code it ran, the typed text included
            lines = []
        if is_error:
            self.view.receipt(lines or ["failed"], error=True)
        elif types_text(name):
            return
        elif name in QUIET_RESULTS:
            return
        elif name in LOOK_TOOLS:
            self.view.receipt([f"{len(lines)} lines captured"] if lines else ["captured"])
        elif name == "Read":
            self.view.receipt([f"{len(lines)} lines"])
        else:
            self.view.receipt(lines)
        self._changed()

    def todo_updated(self, todos: list) -> None:
        # Cursor and OpenCode also report their todo tool's list on their own; the plan shows once per change.
        if todos:
            self.b.set_plan(todos)
            self._changed()

    def stream_thinking(self, delta: str) -> None:
        """A delta of the model's reasoning summary, shown live in the margin."""
        if delta:
            self.b.flush_card()
            self.view.stream(delta, kind="note")
            self.st.verb, self.st.kind = "thinking", "other"
            self._changed()

    def thinking_note(self, text: str) -> None:
        """The complete reasoning summary for a turn; settles the live note."""
        if text and text.strip():
            self.view.stream_done(text.strip(), kind="note")
            self._changed()

    def stream_text(self, delta: str) -> None:
        """A text delta from the SDK, shown as it arrives."""
        if delta:
            self.b.flush_card()
            self.view.stream(delta)
            self._changed()

    def thinking(self, text: str, max_length: int = 500) -> None:
        _ = max_length
        if text and text.strip():
            self.b.flush_card()
            self.view.stream_done(text.strip())
            self._changed()

    def thinking_block(self, text: str, max_chars: int = 8000) -> None:
        self.thinking(text[:max_chars])

    def progress(self, message: str) -> None:
        self.view.notice(message)
        self._changed()

    def workspace(self, folder: Path, copy: Path | None) -> None:
        self.b.workspace = (folder.resolve(), copy.resolve() if copy else None)

    def success(self, script_path: str, local_path: str | None = None) -> None:
        _ = local_path
        if self.st.leaving:
            return
        path = Path(script_path)
        if path.exists():
            self.st.last_client = path  # /open works for any client, verified or not
        # The card promises a working client, so it waits for the agent to have verified one.
        self.b.pending_card = path if self.b.verified else None
        self._changed()

    def usage(self, usage: dict[str, Any]) -> None:
        st = self.st
        if st.leaving:
            return
        st.tokens = usage_tokens(usage)
        cost = usage.get("estimated_cost_usd")
        if isinstance(cost, (int, float)):
            st.run_cost = float(cost)
            st.cost = self.b.cost_base + st.run_cost
        self.b.flush_card()

    def error(self, message: str) -> None:
        self.b.flush_plan()
        self.b.failed = True
        self.view.error(message)
        self._changed()

    def sync_started(self, dest_dir: str) -> None:
        _ = dest_dir

    def sync_flash(self, message: str) -> None:
        _ = message

    def sync_error(self, message: str) -> None:
        self.b.report(f"sync error: {message}")
        self._changed()


class CursorLedgerUI(LedgerUI):
    """Cursor streams token-sized text; its engine buffers it and flushes whole blocks."""

    def __init__(self, bridge: Bridge, engineer: Any, verbose: bool = True) -> None:
        super().__init__(bridge, verbose=verbose)
        self._eng = engineer

    def thinking(self, text: str, max_length: int = 500) -> None:
        _ = max_length
        if text:
            self._eng._cursor_feed_thinking(text)
            self.stream_text(text)

    def thinking_block(self, text: str, max_chars: int = 8000) -> None:
        LedgerUI.thinking(self, text[:max_chars])


_bridge: Bridge | None = None


def adaptive_thinking(model: str | None) -> bool:
    """Adaptive thinking exists from the 4.6 models on, and not on Haiku 4.5; unknown names get none."""
    m = re.match(r"claude-(opus|sonnet|haiku|fable)-(\d+)-(\d{1,2})(?!\d)", model or "")
    if m is None:
        return False
    return (int(m.group(2)), int(m.group(3))) >= (4, 6) and not (m.group(1) == "haiku" and m.group(2) == "4")


def stream_options(model: str | None = None) -> dict[str, Any]:
    """ClaudeAgentOptions kwargs for the session: streamed text, and reasoning summaries to show while the agent thinks."""
    if _bridge is None:
        return {}
    options: dict[str, Any] = {"include_partial_messages": True}
    if adaptive_thinking(model):
        options["thinking"] = {"type": "adaptive", "display": "summarized"}
    return options


def active() -> Bridge | None:
    """The open session's bridge, or None when rae runs in the classic interface or headless."""
    return _bridge


def activate(bridge: Bridge | None) -> None:
    global _bridge
    _bridge = bridge


def warn(message: str, file: IO[str] | None = None) -> None:
    """Says what a run lost, also when /new left it: what such a run prints is not shown."""
    if _bridge is not None:
        _bridge.report(message)
    else:
        print(message, file=file)
