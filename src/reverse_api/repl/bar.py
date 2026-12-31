"""What sits around the input: the seam, the spinner, the status row and the menus."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from prompt_toolkit.formatted_text import FormattedText
from rich.cells import cell_len
from rich.text import Text

from .state import EFFORTS
from .style import (
    AMBER,
    CHIP_INK,
    CHIP_LAVENDER,
    CHIP_YELLOW,
    DIM,
    GAUGE_EMPTY,
    HAIRLINE,
    INK,
    INK_SOFT,
    PASTEL_OTHER,
    PASTEL_READ,
    PASTEL_RUN,
    PASTEL_WRITE,
    PINK,
    width,
)
from .text import money

if TYPE_CHECKING:
    from .view import LedgerView

MENU_ROWS = 10

FLAP = "abcdefghijklmnopqrstuvwxyz"

KIND_TINT = {"read": PASTEL_READ, "write": PASTEL_WRITE, "run": PASTEL_RUN, "other": PASTEL_OTHER}

KIND_VERB = {"read": "reading the site", "write": "writing the client", "run": "testing the client", "other": "thinking"}


class InputBar:
    """Draws the rows around the input."""

    def __init__(self, view: LedgerView) -> None:
        self.view = view
        self._verb: str | None = None
        self._verb_at = 0.0

    def flap(self, verb: str) -> str:
        """The verb, flipping in letter by letter like a split-flap board when the step changes."""
        if verb != self._verb:
            self._verb, self._verb_at = verb, time.time()
        settled = int((time.time() - self._verb_at) / 0.035)
        tick = int(time.time() * 30)
        return "".join(ch if i < settled or ch == " " else FLAP[(tick + i * 7) % len(FLAP)] for i, ch in enumerate(verb))

    def spinner(self) -> list[tuple[str, str]]:
        """A tape from the site to the client with packets running along it: a website turning into an API."""
        st = self.view.st
        tint = KIND_TINT.get(st.kind, PASTEL_OTHER)
        source, sink, clock = st.host or "the site", st.client_name or "your API", st.elapsed()
        head = [("", "\n"), (f"fg:{INK} italic", f" {self.flap(st.verb)}"), ("", " " * max(2, 22 - len(st.verb)))]
        track = max(8, width() - sum(len(t) for _, t in head) - len(source) - len(sink) - len(clock) - 6)
        offset = int(time.time() * 9)
        tape = [(f"fg:{tint} bold", "▪") if (i - offset) % 7 == 0 else (f"fg:{HAIRLINE}", "┄") for i in range(track)]
        out = head + [(f"fg:{INK_SOFT}", source), ("", " ")] + tape + [("", " "), (f"fg:{INK_SOFT}", sink), (f"fg:{DIM}", f"   {clock}")]
        for q in st.queue:
            out += [("", "\n"), (f"fg:{DIM}", "   queued › "), (f"fg:{INK_SOFT}", q)]
        return out + [("", "\n")]  # a blank row between the tape and the input

    def seam(self) -> list[tuple[str, str]]:
        """The line above the input, a fieldset legend: the mode on the left, the model on the right.

        In engineer mode the run it works on follows the mode, unless another run is open.
        """
        st = self.view.st
        columns = width()
        left = [(f"fg:{HAIRLINE}", " ┄┄ "), (f"fg:{st.accent} italic", st.mode), ("", " ")]
        right = [("", " "), (f"fg:{INK_SOFT}", st.live_model_label), (f"fg:{HAIRLINE}", " ┄┄")]
        used = sum(cell_len(t) for _, t in left + right)
        target = st.engineer_target
        other_run_open = st.run_open and st.run_id is not None and st.run_id != (target[0] if target else None)
        if st.mode == "engineer" and not other_run_open:
            if target is None:
                about = [(f"fg:{DIM}", "· no run with a HAR yet ")]
            else:
                # Reserve the target separator, a hairline cell and the final unused column.
                id_room = columns - used - 5
                about = []
                if id_room > 0:
                    run_id = Text(target[0])
                    run_id.truncate(id_room, overflow="ellipsis")
                    room = columns - used - cell_len(run_id.plain) - 8
                    prompt = ""
                    if room >= 12:
                        preview = Text(" ".join(target[1].split()))
                        preview.truncate(room, overflow="ellipsis")
                        prompt = preview.plain
                    about = [(f"fg:{DIM}", f"· {run_id.plain} "), (f"fg:{INK_SOFT}", f"{prompt} " if prompt else "")]
            left, used = left + about, used + sum(cell_len(t) for _, t in about)
        return left + [(f"fg:{HAIRLINE}", "┄" * max(1, columns - used - 1))] + right

    def seam_under(self) -> list[tuple[str, str]]:
        return [(f"fg:{HAIRLINE}", " " + "┄" * (width() - 2))]

    def marker(self) -> list[tuple[str, str]]:
        return [(f"fg:{AMBER if self.view.st.question else self.view.st.accent} bold", " › ")]

    @staticmethod
    def pill(color: str, body: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """A pastel chip with rounded half-block ends, like a small post-it."""
        return [(f"fg:{color}", "▐")] + [(f"{style} bg:{color}", text) for style, text in body] + [(f"fg:{color}", "▌")]

    def status(self) -> FormattedText:
        st = self.view.st
        level = EFFORTS.index(st.live_effort_label) if st.live_effort_label in EFFORTS else 2
        gauge = [
            (f"fg:{CHIP_INK}", " "),
            (f"fg:{PINK} bold", "▰" * (level + 1)),
            (f"fg:{GAUGE_EMPTY}", "▱" * (len(EFFORTS) - level - 1)),
            (f"fg:{CHIP_INK}", f" {st.live_effort_label} "),
        ]
        left: list[tuple[str, str]] = [("", "   ")]
        if st.has_effort:
            left += self.pill(CHIP_LAVENDER, gauge) + [(f"fg:{DIM}", " ⌃e  ")]
        if st.cost:
            left += self.pill(CHIP_YELLOW, [(f"fg:{CHIP_INK} bold", f" {money(st.cost)} ")]) + [("", "  ")]
        if st.flash and time.time() < st.flash[1]:
            hint = [(f"fg:{PASTEL_WRITE}", f"{st.flash[0]} ")]
        elif st.scroll:
            hint = [(f"fg:{AMBER}", "end ↓ back to the latest ")]
        elif st.question is not None:
            hint = [(f"fg:{AMBER}", "type your answer · esc skips ")]
        elif st.opening:
            hint = [(f"fg:{DIM}", "opening the conversation · type your next message ")]
        elif st.busy:
            hint = [(f"fg:{DIM}", "esc stops · enter queues ")]
        elif st.waiting:
            hint = [(f"fg:{DIM}", "type a follow-up · /new starts over" + (" · ⌃o expand " if st.folded else " "))]
        else:
            hint = [(f"fg:{DIM}", "/ commands" + (" · ⌃o expand " if st.folded else " "))]
        used = sum(len(t) for _, t in left) + sum(len(t) for _, t in hint)
        run = f"· run {st.run_id} " if st.run_id else ""
        if run and used + 1 + len(run) <= width():  # left out rather than cut off
            hint, used = hint + [(f"fg:{DIM}", run)], used + len(run)
        return FormattedText(left + [("", " " * max(1, width() - used))] + hint)

    def menu(
        self, rows: list[tuple[str, str, bool, bool]], title: str | None = None, limit: int = MENU_ROWS, empty: str = "no matching command"
    ) -> FormattedText:
        """A list under the input: (label, description, selected, current)."""
        st = self.view.st
        out: list[tuple[str, str]] = []
        if title:
            out += [(f"fg:{DIM} italic", f"   {title}")]
        label_w = max((len(r[0]) for r in rows), default=0) + 3
        selected_at = next((i for i, r in enumerate(rows) if r[2]), 0)
        start = max(0, min(selected_at - limit // 2, len(rows) - limit))
        hidden = max(0, len(rows) - limit)
        rows = rows[start : start + limit]
        for label, desc, selected, current in rows:
            if out:
                out += [("", "\n")]
            if selected:
                out += [(f"fg:{st.accent} bold", " › "), (f"fg:{INK} bold", f"{label:<{label_w}}"), (f"fg:{INK_SOFT}", desc)]
            else:
                out += [("", "   "), (f"fg:{INK_SOFT}", f"{label:<{label_w}}"), (f"fg:{DIM}", desc)]
            out += [(f"fg:{st.accent}", "  ●" if current else "")]
        if not rows:
            out += [(f"fg:{DIM}", f"   {empty}")]
        if hidden:
            out += [("", "\n"), (f"fg:{DIM}", f"   {hidden} more · ↑↓")]
        return FormattedText(out)
