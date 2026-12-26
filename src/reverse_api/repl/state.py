"""What an interactive session is doing: its model, its run and its open picker."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..engines.claude.options import predates_effort
from ..engines.effort import levels_of
from ..ui.theme import MODE_COLORS
from .style import (
    PINK,
)

EFFORTS = ["low", "medium", "high", "xhigh", "max"]


def model_label(model: str | None) -> str:
    """Short lowercase name for a model id: claude-sonnet-5-5 reads as sonnet 5.5."""
    if not model:
        return "default model"
    m = re.match(r"claude-(sonnet|opus|haiku)-(\d+)-(\d+)", model)
    return f"{m.group(1)} {m.group(2)}.{m.group(3)}" if m else model


def default_effort(model: str | None) -> str:
    model = (model or "").removesuffix("[1m]")
    return "medium" if model in ("claude-sonnet-5-6", "claude-opus-5-6", "claude-opus-5-5", "claude-haiku-5-5") else "high"


@dataclass
class Picker:
    title: str
    items: list[tuple[str, str, str]]  # value, label, description
    current: str | None
    on_pick: Callable[[str | None], None]
    index: int = 0
    question: bool = False  # an agent question, which ends with its run
    multi: bool = False  # several options can be chosen, with space, before enter sends them
    chosen: list[str] = field(default_factory=list)
    typed: bool = False  # enter sends what was typed in the bar, when anything was
    search: bool = False  # what is typed in the bar narrows the items
    hint: str = ""  # shown in the empty bar: what typing does here


@dataclass
class SessionState:
    mode: str = "agent"
    sdk: str = "claude"
    model: str | None = None
    effort: str | None = None  # None: the model's default
    run_id: str | None = None
    running: bool = False  # the agent is working
    waiting: bool = False  # a run is open and waits for a follow-up
    reopening: bool = False  # running, but only to open a past session: nothing is asked of the model yet
    leaving: bool = False  # running, but only to close the conversation /new left; it writes nothing any more
    verb: str = "thinking"
    kind: str = "other"
    started: float = 0.0
    tokens: int = 0  # the open run's
    cost: float = 0.0  # the session's spend
    run_cost: float = 0.0  # the open run's, next to its tokens on the client card
    step: int = 0
    host: str = ""
    client_name: str = ""
    last_client: Path | None = None
    queue: list[str] = field(default_factory=list)
    unanswered: str = ""  # the message the agent took and has shown nothing for yet
    scroll: int = 0  # lines scrolled up from the latest output
    folded: bool = False  # some output was cut short, so ctrl+o has more to show
    flash: tuple[str, float] | None = None  # a short confirmation for the status row, until its time
    palette_index: int = 0
    picker: Picker | None = None
    question: Any = None  # a free-text question waiting for the next Enter
    # The open run's own model, SDK and effort. They can differ from the selection above, which is
    # what the next run starts with: a resumed run keeps its SDK, and /model mid-run waits for the next one.
    run_model: str | None = None
    run_sdk: str | None = None
    run_effort: str | None = None
    codex_effort: str | None = None  # None: the Codex model's default, which only its catalog knows
    # The run engineer mode works on, (run id, prompt): the one chosen, else the latest with a HAR.
    engineer_target: tuple[str, str] | None = None
    engineer_chosen: bool = False

    @property
    def accent(self) -> str:
        return MODE_COLORS.get(self.mode, PINK)

    @property
    def model_label(self) -> str:
        return model_label(self.model)

    @property
    def effort_label(self) -> str:
        return self.effort or default_effort(self.model)

    @property
    def live_effort_label(self) -> str:
        """The effort shown next to the model the next message goes to."""
        return self.effort or default_effort(self.run_model if self.run_model and self.run_sdk == "claude" else self.model)

    @property
    def efforts(self) -> list[str]:
        """The levels the selected Claude model takes."""
        return list(levels_of("claude", self.model or ""))

    @property
    def has_effort(self) -> bool:
        return self.sdk == "claude" and not predates_effort(self.model)

    @property
    def no_effort_reason(self) -> str:
        if self.sdk == "claude":
            return f"{model_label(self.model)} has no effort setting · /model picks one that does"
        return f"effort is a claude setting · this session runs {self.sdk} {self.model_label}"

    @property
    def live_model_label(self) -> str:
        """The model the next message goes to: the open run's, else the selected one."""
        return model_label(self.run_model or self.model)

    @property
    def run_open(self) -> bool:
        return self.running or self.waiting

    @property
    def opening(self) -> bool:
        """Whether a past session is being opened with no message for it yet."""
        return self.running and self.reopening and not self.queue

    @property
    def busy(self) -> bool:
        """Whether a message is being worked on, which opening or closing a session is not."""
        return self.running and not self.opening and (not self.leaving or bool(self.queue))

    def elapsed(self) -> str:
        secs = int(time.time() - self.started) if self.started else 0
        return f"{secs // 60}m{secs % 60:02d}s" if secs >= 60 else f"{secs}s"
