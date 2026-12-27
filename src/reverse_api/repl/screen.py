"""The session's full-screen app: its layout, its keys and its selection."""

from __future__ import annotations

import asyncio
import io
import re
import sys
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import IO, TYPE_CHECKING, Any, cast

import click
from prompt_toolkit.application import Application, run_in_terminal
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import FormattedText, StyleAndTextTuples
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent, merge_key_bindings
from prompt_toolkit.key_binding.defaults import load_key_bindings
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.processors import AfterInput, ConditionalProcessor
from prompt_toolkit.lexers import Lexer
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from prompt_toolkit.output import create_output
from prompt_toolkit.styles import Style
from rich.console import Console
from rich.text import Text

from . import clipboard
from .menus import COMMANDS, MODES, around
from .state import SessionState
from .style import DIM, INK, SKY, THEME, height, width
from .transcript import (
    LINE_END,
    InputBelow,
    Line,
    Raw,
    Selection,
    TextBelow,
    TranscriptControl,
    highlight,
    selected_text,
    text_of,
)

if TYPE_CHECKING:
    from .app import Session

KEYS = (
    ("enter", "send · answers the run that waits for a follow-up"),
    ("esc", "stop the run · close a list"),
    ("↑ ↓", "earlier prompts · move in a list, around from either end"),
    ("tab", "complete a command"),
    ("shift+tab", "next mode"),
    ("ctrl+e", "next effort"),
    ("ctrl+o", "everything from this session, unfolded"),
    ("pageup pagedown", "scroll, as does the mouse wheel · end jumps to the latest"),
    ("click", "open a file or a URL"),
    ("drag", "select text, copied when you let go"),
    ("option+delete", "delete a word, with Option as Meta · or ctrl+w"),
    ("ctrl+u", "delete to the start of the bar"),
    ("ctrl+c", "stop the agent, again to quit · clear the bar · quit"),
    ("ctrl+d", "quit"),
)


ESC_WAIT = 0.05  # seconds a lone Esc waits for a key that would make it Option+something


class InputLexer(Lexer):
    """Highlights /commands and URLs while typing."""

    def __init__(self, st: SessionState) -> None:
        self.st = st

    def lex_document(self, document: Document) -> Callable[[int], StyleAndTextTuples]:
        def get_line(n: int) -> StyleAndTextTuples:
            line = document.lines[n]
            frags: StyleAndTextTuples = []
            pos = 0
            for m in re.finditer(r"(^/\w*)|(https?://\S+)|(\b[\w.-]+\.(?:com|ch|io|dev|org|net|ai|co)\S*)", line):
                frags.append(("", line[pos : m.start()]))
                frags.append((f"fg:{self.st.accent} bold" if m.group(1) else f"fg:{SKY} underline", m.group(0)))
                pos = m.end()
            frags.append(("", line[pos:]))
            return frags

        return get_line


class Screen:
    """Lays the session out and reacts to keys and the mouse."""

    def __init__(self, session: Session) -> None:
        self.session = session
        # The selection, by (line, column) in the lines last drawn: the header and the conversation.
        self.selection: Selection | None = None
        self.view_lines: list[Line] = []
        self.view_start = self.view_end = 0  # the first of them on screen, and the one past the last
        self.view_width = 0
        # Off the app's loop, so a slow clipboard command never holds up the screen, and one copy at a time, so an
        # older selection cannot land on the clipboard after a newer one.
        self.copier = ThreadPoolExecutor(max_workers=1, thread_name_prefix="rae-copy")
        self.copies_asked = 0

    def drop_selection(self, _buf: Buffer) -> None:
        self.selection = None

    def transcript_view(self, window: Window) -> FormattedText:
        """The header (animated while visible) and the conversation, sliced to the window."""
        st = self.session.st
        self.session.view.tick()
        lines = self.session.view.header_rows(theta=time.time() * 0.35) + self.session.transcript.lines()
        if lines and any(text.strip() for _, text, *_ in lines[-1]):
            lines.append([])  # a blank line between the conversation and the bar
        rows = window.render_info.window_height if window.render_info else height() - 5
        st.scroll = max(0, min(st.scroll, len(lines) - rows))
        end = len(lines) - st.scroll
        if self.view_width != width():
            self.selection = None  # the conversation wraps anew, so its lines no longer match
        self.view_lines, self.view_start, self.view_end, self.view_width = lines, max(0, end - rows), end, width()
        out: list[Any] = []
        for i, line in enumerate(lines[self.view_start : end]):
            picked = self.selection.chars(self.view_start + i) if self.selection else None
            # A line with no character gives the pointer no position: the window would report the first line.
            shown = (highlight(line, *picked) if picked else line) if text_of(line) else [("", " ")]
            out += ([("", "\n")] if i else []) + shown
        return FormattedText(out)

    def drag(self, event: MouseEvent) -> bool:
        """A drag over the conversation selects text, copied on release; a click without one still opens a link."""
        at = (self.view_start + event.position.y, event.position.x)
        kind, sel = event.event_type, self.selection
        if kind == MouseEventType.MOUSE_DOWN:
            self.selection = Selection(at, at) if event.button == MouseButton.LEFT else None
            return False
        if sel is None or not sel.dragging:
            return False
        if kind == MouseEventType.MOUSE_MOVE and event.button == MouseButton.LEFT:
            sel.head = at
            return True
        # A release here, or a move with no button held, after a release the session did not see.
        if kind == MouseEventType.MOUSE_UP:
            sel.head = at
        return self.end_drag()

    def drag_below(self, event: MouseEvent) -> bool:
        """Mouse events under the conversation: a drag there reaches the end of its last line on screen."""
        sel = self.selection
        if sel is None or not sel.dragging or event.event_type not in (MouseEventType.MOUSE_MOVE, MouseEventType.MOUSE_UP):
            return False
        sel.head = (self.view_end - 1, LINE_END)
        if event.event_type == MouseEventType.MOUSE_MOVE and event.button == MouseButton.LEFT:
            return True
        self.end_drag()
        return True

    def end_drag(self) -> bool:
        """Copies what the drag went over; a press and release on one spot was a click."""
        if self.selection is None:
            return False
        self.selection.dragging = False
        if self.selection.anchor == self.selection.head:
            self.selection = None
            return False
        self.copy_selection()
        return True

    def copy_selection(self) -> None:
        if self.selection is None:
            return
        text = selected_text(self.view_lines, self.selection)
        if not text.strip():
            return
        rows = text.count("\n") + 1
        done = f"copied {rows} lines" if rows > 1 else f"copied {len(text)} characters"
        self.copies_asked += 1
        ticket = self.copies_asked

        def copy() -> None:
            if ticket != self.copies_asked:
                return  # a newer selection came while this one waited its turn
            clipboard.copy(text, lambda data: self.session.call_soon(lambda: self.write_raw(data)))
            self.session.call_soon(lambda: self.flash(done))

        self.copier.submit(copy)

    def flash(self, message: str) -> None:
        self.session.st.flash = (message, time.time() + 2)
        self.session.invalidate()

    def write_raw(self, data: str) -> None:
        if self.session.app is not None:
            self.session.app.output.write_raw(data)
            self.session.app.output.flush()

    def build(self) -> Application:
        st, view, buf = self.session.st, self.session.view, self.session.buf
        palette_open = Condition(self.session.menus.palette_active)
        picker_open = Condition(lambda: st.picker is not None)

        def palette_view() -> FormattedText:
            items = self.session.menus.palette_items()
            st.palette_index = min(st.palette_index, max(0, len(items) - 1))
            return view.bar.menu([(c, d, i == st.palette_index, False) for i, (c, d) in enumerate(items)], limit=len(COMMANDS))

        def picker_view() -> FormattedText:
            p = st.picker
            if p is None:
                return FormattedText([])
            items = self.session.menus.picker_items(p)
            p.index = min(p.index, max(0, len(items) - 1))
            rows = [
                ((("◉ " if value in p.chosen else "○ ") if p.multi and value else "") + label, desc, i == p.index, value == p.current)
                for i, (value, label, desc) in enumerate(items)
            ]
            return view.bar.menu(rows, title=p.title, empty="nothing matches what you typed")

        transcript_window: Window = Window(wrap_lines=False)
        transcript_window.content = TranscriptControl(lambda: self.transcript_view(transcript_window), self.scroll, self.drag)
        kb = self.bindings(palette_open, picker_open)

        def text_window(fn: Callable[[], Any]) -> Window:
            return Window(TextBelow(fn, self.drag_below), dont_extend_height=True)

        picker_hinted = Condition(lambda: bool(st.picker and st.picker.hint))
        placeholder = ConditionalProcessor(
            AfterInput(self.session.menus.placeholder, style=f"fg:{DIM} italic"),
            filter=Condition(lambda: not buf.text and not st.waiting and st.question is None) & ~picker_hinted,
        )
        picker_hint = ConditionalProcessor(
            AfterInput(lambda: st.picker.hint if st.picker else "", style=f"fg:{DIM} italic"),
            filter=Condition(lambda: not buf.text) & picker_hinted,
        )
        follow_hint = ConditionalProcessor(
            AfterInput("a follow-up for this run, or /new", style=f"fg:{DIM} italic"),
            filter=Condition(lambda: not buf.text and st.waiting and st.question is None) & ~picker_hinted,
        )
        layout = Layout(
            HSplit(
                [
                    transcript_window,
                    ConditionalContainer(text_window(lambda: FormattedText(view.bar.spinner())), filter=Condition(lambda: st.busy)),
                    text_window(lambda: FormattedText(view.bar.seam())),
                    VSplit(
                        [
                            Window(
                                TextBelow(lambda: FormattedText(view.bar.marker()), self.drag_below),
                                dont_extend_width=True,
                                dont_extend_height=True,
                            ),
                            Window(
                                InputBelow(
                                    self.drag_below, buffer=buf, lexer=InputLexer(st), input_processors=[placeholder, follow_hint, picker_hint]
                                ),
                                dont_extend_height=True,
                                wrap_lines=True,
                            ),
                        ]
                    ),
                    text_window(lambda: FormattedText(view.bar.seam_under())),
                    ConditionalContainer(text_window(palette_view), filter=palette_open),
                    ConditionalContainer(text_window(picker_view), filter=picker_open),
                    ConditionalContainer(text_window(view.bar.status), filter=~palette_open & ~picker_open),
                ]
            ),
            focused_element=buf,
        )
        app: Application[None] = Application(
            layout=layout,
            key_bindings=merge_key_bindings([load_key_bindings(), kb]),
            style=Style.from_dict({"": INK}),
            full_screen=True,
            mouse_support=True,
            refresh_interval=0.05,
            output=create_output(stdout=sys.__stdout__),
        )
        # Option+Delete and Option+arrows arrive as Esc and a key, so Esc waits for what follows instead of firing at
        # once. A terminal writes such a pair in one go, so a short wait keeps a lone Esc as quick.
        app.ttimeoutlen = app.timeoutlen = ESC_WAIT
        return app

    def scroll(self, delta: int) -> None:
        self.session.st.scroll = max(0, self.session.st.scroll + delta)

    def bindings(self, palette_open: Condition, picker_open: Condition) -> KeyBindings:  # noqa: C901  # one small handler per key
        st, buf = self.session.st, self.session.buf
        kb = KeyBindings()

        @kb.add("enter", filter=palette_open)
        def _(event: KeyPressEvent) -> None:
            items = self.session.menus.palette_items()
            cmd = items[st.palette_index][0] if items else buf.text.strip()
            buf.reset()
            self.session.run_command(cmd)

        @kb.add("tab", filter=palette_open)
        def _(event: KeyPressEvent) -> None:
            items = self.session.menus.palette_items()
            if items:
                buf.text = items[st.palette_index][0] + " "
                buf.cursor_position = len(buf.text)

        @kb.add("up", filter=palette_open)
        def _(event: KeyPressEvent) -> None:
            st.palette_index = around(st.palette_index - 1, len(self.session.menus.palette_items()))

        @kb.add("down", filter=palette_open)
        def _(event: KeyPressEvent) -> None:
            st.palette_index = around(st.palette_index + 1, len(self.session.menus.palette_items()))

        @kb.add("space", filter=picker_open & Condition(lambda: bool(st.picker and st.picker.multi) and not buf.text))
        def _(event: KeyPressEvent) -> None:
            self.session.menus.toggle()

        @kb.add("up", filter=picker_open)
        def _(event: KeyPressEvent) -> None:
            self.session.menus.move_in_picker(-1)

        @kb.add("down", filter=picker_open)
        def _(event: KeyPressEvent) -> None:
            self.session.menus.move_in_picker(1)

        @kb.add("enter", filter=picker_open)
        def _(event: KeyPressEvent) -> None:
            self.session.menus.choose()

        @kb.add("enter", filter=~palette_open & ~picker_open)
        def _(event: KeyPressEvent) -> None:
            text = buf.text.strip()
            if text:
                buf.append_to_history()
            buf.reset()
            self.session.submit(text)

        @kb.add("pageup")
        def _(event: KeyPressEvent) -> None:
            self.scroll(max(1, height() // 2))

        @kb.add("pagedown")
        def _(event: KeyPressEvent) -> None:
            self.scroll(-max(1, height() // 2))

        @kb.add("end", filter=Condition(lambda: not buf.text))
        def _(event: KeyPressEvent) -> None:
            st.scroll = 0

        @kb.add("s-tab")
        def _(event: KeyPressEvent) -> None:
            modes = list(MODES)
            st.mode = modes[(modes.index(st.mode) + 1) % len(modes)]
            self.session.menus.find_target()

        @kb.add("c-e")
        def _(event: KeyPressEvent) -> None:
            self.session.menus.cycle_effort()

        @kb.add("c-o")
        def _(event: KeyPressEvent) -> None:
            self.show_output()

        @kb.add("escape")
        def _(event: KeyPressEvent) -> None:
            if st.picker is not None:
                p, st.picker = st.picker, None
                buf.reset()  # what was typed for the list, or while it loaded, would filter the next one
                p.on_pick(None)
            elif isinstance(st.question, Future):
                fut, st.question = st.question, None
                if not fut.done():
                    fut.set_result("")
            elif buf.text.startswith("/"):
                buf.reset()
            else:
                self.session.stop()

        @kb.add("c-c")
        def _(event: KeyPressEvent) -> None:
            self.session.interrupt()

        @kb.add("c-d")
        def _(event: KeyPressEvent) -> None:
            self.session.quit()

        return kb

    def show_output(self) -> None:
        items = list(self.session.transcript.full)

        def page() -> None:
            buf = io.StringIO()
            console = Console(file=buf, force_terminal=True, color_system="truecolor", width=width(), highlight=False, theme=THEME)
            for item in items:
                console.print(Text.from_ansi(item.text) if isinstance(item, Raw) else item)
            sys.stdout = self.session.real_out
            try:
                click.echo_via_pager(buf.getvalue())  # click turns on less -R itself unless LESS says otherwise
            finally:
                sys.stdout = cast(IO[str], self.session.capture)

        asyncio.ensure_future(run_in_terminal(page))
