"""The command palette and the pickers of a session."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from prompt_toolkit.buffer import Buffer

from ..engines import effort
from ..runs import context, engineering
from .state import Picker, model_label

if TYPE_CHECKING:
    from .app import Session

MODES = {
    "agent": "the agent browses the site and writes the client",
    "manual": "you browse, rae records the traffic",
    "engineer": "re-engineer a past run",
}

EFFORT_NOTES = {
    "low": "fastest, fewer tool calls",
    "medium": "lighter reasoning, the default on the 5.6 models, Opus 5.5 and Haiku 5.5",
    "high": "deep reasoning, the default for most models",
    "xhigh": "deeper reasoning on hard captures",
    "max": "most thorough, slowest and priciest",
}


COMMANDS = {
    "/new": "start over on a clean page (or /clear)",
    "/model": "choose the model",
    "/effort": "how hard the agent thinks",
    "/mode": "choose the mode",
    "/engineer": "choose the run engineer mode works on",
    "/settings": "all settings",
    "/history": "past runs: their details, resume or re-engineer",
    "/resume": "a past run's conversation, to continue it",
    "/output": "everything from this session, unfolded",
    "/open": "open the latest client",
    "/help": "what rae does, its modes, commands and keys",
    "/exit": "quit rae",
}


ALIASES = {"/quit": "/exit", "/commands": "/help", "/clear": "/new"}

# Commands that open a picker are echoed once a choice shows something, not when the picker opens.
PICKER_COMMANDS = {"/model", "/effort", "/mode", "/engineer", "/history", "/resume", "/settings"}


def around(index: int, count: int) -> int:
    """A list's index that goes around: past the last item to the first, before the first to the last."""
    return index % count if count else 0


class Menus:
    """Offers commands and choices, and applies what is chosen."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def reset_palette(self, _buf: Buffer) -> None:
        # Typing narrows the menu or a searchable list, so the first match is the one enter picks.
        self.session.st.palette_index = 0
        if self.session.st.picker is not None and self.session.st.picker.search:
            self.session.st.picker.index = 0

    def palette_active(self) -> bool:
        """The command menu shows while a command is typed, but not over a picker, nor while the agent
        awaits a typed answer, which can start with / (a path)."""
        st, text = self.session.st, self.session.buf.text
        return st.picker is None and st.question is None and text.startswith("/") and " " not in text

    def palette_items(self) -> list[tuple[str, str]]:
        typed = self.session.buf.text.strip().lower()
        aliased = {target for alias, target in ALIASES.items() if alias.startswith(typed)}
        items = [(c, d) for c, d in COMMANDS.items() if c.startswith(typed) or c in aliased]
        return sorted(items, key=lambda item: item[0] != ALIASES.get(typed, typed))

    def picker_items(self, p: Picker) -> list[tuple[str, str, str]]:
        """The picker's items, narrowed to what is typed in the bar when it searches."""
        typed = self.session.buf.text.strip().lower()
        if not (p.search and typed):
            return p.items
        return [item for item in p.items if typed in f"{item[0]} {item[1]} {item[2]}".lower()]

    def choose(self) -> None:
        """Enter on an open picker: its highlighted item, or what was typed for a question or a typed value."""
        p, self.session.st.picker = self.session.st.picker, None
        if p is None:
            return
        if (p.question or p.typed) and self.session.buf.text.strip():
            answer = self.session.buf.text.strip()
            self.session.buf.reset()
            p.on_pick(answer)
        elif p.multi and p.chosen:
            p.on_pick(", ".join(value for value, _, _ in p.items if value in p.chosen))
        else:
            items = self.picker_items(p)
            if not items:
                self.session.st.picker = p  # nothing matches what was typed: keep the list open
                return
            if p.search:
                self.session.buf.reset()
            p.on_pick(items[min(p.index, len(items) - 1)][0])

    def move_in_picker(self, step: int) -> None:
        p = self.session.st.picker
        if p is not None:
            # A filtered list can be shorter than the index the full one left.
            count = len(self.picker_items(p))
            p.index = around(min(p.index, count - 1) + step, count)

    def toggle(self) -> None:
        """Space on a several-answers question: adds or removes the highlighted option."""
        p = self.session.st.picker
        if p is None or not p.multi:
            return
        value = p.items[p.index][0]
        if value:
            p.chosen.remove(value) if value in p.chosen else p.chosen.append(value)

    def open_picker(self, title: str, items: list[tuple[str, str, str]], current: str | None, on_pick: Callable[[str | None], None]) -> None:
        index = next((i for i, (v, _, _) in enumerate(items) if v == current), 0)
        self.session.st.picker = Picker(title, items, current, on_pick, index)

    def set_model(self, value: str | None) -> None:
        st = self.session.st
        if not value or value == st.model:
            return
        old = model_label(st.model)
        st.model = value
        context.config_manager.set("claude_code_model", value)
        self.session.view.event("model", old, model_label(value), "from the next run" if st.run_open else "")
        self.fit_effort()

    def fit_effort(self) -> None:
        """After a change of model: a level it does not take becomes high, as Claude Code itself would do."""
        st = self.session.st
        if st.effort and st.has_effort:
            level = effort.claude_level(st.model, st.effort)
            if level != st.effort:
                self.set_effort(level, save=False)

    def set_effort(self, value: str | None, *, save: bool = True) -> None:
        if not value:
            return
        old = self.session.st.effort_label
        self.session.st.effort = value
        if save:
            context.config_manager.set("claude_effort", value)
        else:
            effort.choose("claude", value)
        if old != value:
            self.session.view.event("effort", old, value, "from the next run" if self.session.st.run_open else "")

    def set_mode(self, value: str | None) -> None:
        if value and value != self.session.st.mode:
            old, self.session.st.mode = self.session.st.mode, value
            self.find_target()
            self.session.view.event("mode", old, value)

    def find_target(self) -> None:
        """Unless a run was chosen, engineer mode works on the latest one with a HAR."""
        st = self.session.st
        if st.mode == "engineer" and not st.engineer_chosen:
            run = engineering.latest_capture()
            st.engineer_target = (run["run_id"], str(run.get("prompt") or "")) if run else None

    def placeholder(self) -> str:
        """The empty bar's hint: in engineer mode, what to type about the run it works on."""
        if self.session.st.mode != "engineer":
            return "describe the API you want, e.g. all open jobs on jobs.ashbyhq.com/openai"
        if self.session.st.engineer_target is None:
            return "no HAR yet · manual mode records one, as does agent with agent_provider auto"
        return "what should change, e.g. add pagination · /engineer picks another run"

    def choose_target(self, run_id: str | None) -> None:
        """/engineer: the run engineer mode works on, until another one is engineered or captured."""
        if not run_id:
            return
        st, view = self.session.st, self.session.view
        run = context.session_manager.get_run(run_id)
        view.command("/engineer", run_id)
        if run is None:
            view.notice(f"no run {run_id}")
        elif not engineering.has_capture(run):
            view.notice(f"run {run_id} has no HAR, so engineer cannot work on it · /engineer lists the runs that have one")
        else:
            st.engineer_target, st.engineer_chosen = (run_id, str(run.get("prompt") or "")), True
            self.set_mode("engineer")
            view.run_details(run)
            view.notice("type what should change in its client" + (" · from the next run, /new ends this one" if st.run_open else ""))
        self.session.invalidate()

    def cycle_effort(self) -> None:
        if not self.session.st.has_effort:
            return
        efforts = self.session.st.efforts
        level = efforts.index(self.session.st.effort_label) if self.session.st.effort_label in efforts else 2
        self.set_effort(efforts[(level + 1) % len(efforts)])
