"""What the session looks like: the header, the ledger of steps, the client card and the bar under it."""

from __future__ import annotations

import math
import re
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from markdown_it import MarkdownIt
from rich.console import Group, RenderableType
from rich.markdown import Markdown
from rich.markup import escape
from rich.padding import Padding
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from .. import __version__
from ..runs.usage import recorded_cost, usage_tokens
from .bar import KIND_TINT, InputBar
from .code import LANGUAGE_NAMES, first_definition
from .logo import LOGO_COLS, logo_rows
from .opening import link_paths
from .state import SessionState, model_label
from .style import (
    AMBER,
    CODE_THEME,
    DIM,
    HAIRLINE,
    INK,
    INK_SOFT,
    MINT,
    PASTEL_OTHER,
    PINK,
    RECEIPT_HL,
    height,
    rich_style,
    width,
)
from .text import escape_partial, first_words, hanging, k, link, money, readable, strip_markdown, terminal_safe
from .transcript import Raw, Transcript

VERB_COL = 9
INDENT = 6 + VERB_COL
CODE_PREVIEW = 8
OUTPUT_PREVIEW = 3
NOTE_LINES = 3
TOP_PADDING = 1


class AgentMarkdown(Markdown):
    """Markdown without HTML, so placeholders like /lst/<make>/<model> stay visible, and with links on the paths it names."""

    def __init__(self, markup: str, **kwargs: Any) -> None:
        super().__init__(markup, **kwargs)
        parser = MarkdownIt().enable("strikethrough").enable("table").disable(["html_inline", "html_block"])
        self.parsed = link_paths(parser.parse(markup))


def run_summary(run: dict[str, Any]) -> str:
    """One line for a past run in a picker: when, what was asked, what it cost."""
    when = str(run.get("timestamp", ""))[5:16].replace("T", " ")
    prompt = " ".join(str(run.get("prompt") or "").split())
    prompt = prompt if len(prompt) <= 44 else prompt[:43] + "…"
    cost = recorded_cost(run.get("usage")) or 0
    return f"{when}  {prompt:<44}  " + (money(cost) if cost else "")


class Deferred:
    """A renderable built when it is first rendered, then kept."""

    def __init__(self, build: Callable[[], RenderableType]) -> None:
        self._build: Callable[[], RenderableType] | None = build
        self._built: RenderableType | None = None

    def __rich_console__(self, console: Any, options: Any) -> Any:
        if self._build is not None:
            self._built, self._build = self._build(), None
        yield self._built


PLAN_STATUSES = {
    "pending": "pending",
    "todo": "pending",
    "notstarted": "pending",
    "inprogress": "in_progress",
    "active": "in_progress",
    "completed": "completed",
    "complete": "completed",
    "done": "completed",
    "cancelled": "cancelled",
    "canceled": "cancelled",
}


class LedgerView:
    """A numbered ledger of tool steps with └ receipts, agent messages as Markdown, a boarding-pass card."""

    def __init__(self, st: SessionState, transcript: Transcript) -> None:
        self.st = st
        self.t = transcript
        # A message being revealed, and what arrived after it: engines write from their thread,
        # the app reveals on its frames, so both go through this lock.
        self._lock = threading.RLock()
        self._app_thread = threading.get_ident()
        self._live: dict[str, Any] | None = None
        self._pending: list[tuple[RenderableType | Raw, RenderableType | Raw | None]] = []
        self.bar = InputBar(self)

    # writing to the transcript

    def _left(self) -> bool:
        """Whether this comes from the run /new left, still closing on its own threads: the page is the user's now."""
        return self.st.leaving and threading.get_ident() != self._app_thread

    def fold(self, more: bool = True) -> None:
        if more and not self._left():
            self.st.folded = True

    def out(self, inline: RenderableType | Raw, full: RenderableType | Raw | None = None) -> None:
        with self._lock:
            if self._left():
                return
            if self._live is not None:
                self._pending.append((inline, full))  # shown once the message above has finished
                return
            self._emit(inline, full)

    def _emit(self, inline: RenderableType | Raw, full: RenderableType | Raw | None = None) -> None:
        added = self.t.add(inline, full)
        if self.st.scroll:
            self.st.scroll += added  # keep the reader's place while output arrives

    def gap(self) -> None:
        with self._lock:
            last = self._pending[-1][0] if self._pending else self.t.last()
            if (self._pending or self.t.items) and last != "":
                self.out("")

    # streaming messages

    def _message_grid(self, text: str) -> Table:
        grid = Table.grid(padding=(0, 1))
        grid.add_column(width=2, justify="right")
        grid.add_column(max_width=min(96, width() - 4))
        grid.add_row(f"[{self.st.accent}]¶[/]", AgentMarkdown(terminal_safe(text), code_theme=CODE_THEME))
        return grid

    def _note_grid(self, text: str, live: bool = False, full: bool = False) -> Table:
        """The model's reasoning in the margin: dim italic, the end shown while it streams, the start once done."""
        lines = [line for line in strip_markdown(terminal_safe(text)).splitlines() if line.strip()] or [""]
        shown = lines if full else lines[-NOTE_LINES:] if live else lines[:NOTE_LINES]
        grid = Table.grid(padding=(0, 1))
        grid.add_column(width=5, justify="right")
        grid.add_column(max_width=min(92, width() - 8))
        body = Text("\n".join(shown), style=f"italic {DIM}")
        if len(shown) < len(lines) and not live:
            self.fold()
            body.append(f"\n+{len(lines) - len(shown)} lines · ctrl+o full output", style=DIM)
        grid.add_row(Text("┊", style=HAIRLINE), body)
        return grid

    def stream(self, delta: str, kind: str = "message") -> None:
        """A piece of the agent's text, or of its reasoning (kind "note"), as it is generated."""
        with self._lock:
            if self._left():
                return
            if self._live is not None and (self._live["closing"] or self._live["kind"] != kind):
                self._finalize()
            if self._live is None:
                self.gap()
                self._live = {"target": "", "shown": 0, "closing": False, "kind": kind}
            self._live["target"] += delta

    def stream_done(self, final: str | None = None, kind: str = "message") -> None:
        """The text is complete; ``final`` replaces what streamed, or starts a reveal when nothing did."""
        with self._lock:
            if self._left():
                return
            # A live text that is already complete belongs to an earlier message, still being revealed.
            if self._live is not None and (self._live["kind"] != kind or self._live["closing"]):
                self._finalize()
            if self._live is None:
                if not final or not final.strip():
                    return
                self.gap()
                self._live = {"target": "", "shown": 0, "closing": False, "kind": kind}
            if final and final.strip():
                self._live["target"] = final
            self._live["closing"] = True

    def tick(self) -> None:
        """Reveal a little more of the live message; called on every frame of the app."""
        with self._lock:
            live = self._live
            if live is None:
                return
            target, shown = live["target"], live["shown"]
            backlog = len(target) - shown
            if backlog > 0:
                # Steady at first, faster when text piles up, and stopping on word ends.
                nxt = min(len(target), shown + max(3, math.ceil(backlog * 0.18)))
                space = target.find(" ", nxt)
                live["shown"] = space if 0 <= space - nxt <= 6 else nxt
            if live["closing"] and live["shown"] >= len(target):
                self._finalize()
                return
            partial = target[: live["shown"]]
            if live["kind"] == "note":
                self.t.set_live(self._note_grid(partial, live=True))
            else:
                self.t.set_live(Group(self._message_grid(escape_partial(partial) + " ▍")))

    def flush_live(self) -> None:
        """Settle the live message at once, with everything that waited behind it."""
        with self._lock:
            if self._live is not None:
                self._finalize()

    def _finalize(self) -> None:
        live, self._live = self._live, None
        self.t.set_live(None)
        text = (live or {}).get("target", "").strip()
        if text:
            note = (live or {}).get("kind") == "note"
            self._emit(*((self._note_grid(text), self._note_grid(text, full=True)) if note else (self._message_grid(text),)))
            self._emit("")
        pending, self._pending = self._pending, []
        for inline, full in pending:
            self._emit(inline, full)

    # header

    def header_rows(self, theta: float) -> list[list[tuple[str, str]]]:
        st = self.st
        text = [
            [],
            [],
            [
                (f"fg:{PINK} bold", " * "),
                (f"fg:{INK} bold", "rae"),
                (f"fg:{DIM}", f"  v{__version__}"),
                (f"fg:{INK_SOFT}", "   turn websites into "),
                (f"fg:{PINK} italic", "APIs"),
            ],
            [(f"fg:{DIM}", f"   {st.sdk} · {st.model_label}" + (f" · effort {st.effort_label}" if st.has_effort else ""))],
            [],
            [(f"fg:{DIM}", "   describe the API you want · / for commands")],
        ]
        widest = max(sum(len(t) for _, t in row) for row in text)
        logo = logo_rows(theta) if width() >= widest + LOGO_COLS + 10 and height() >= 24 else []
        rows: list[list[tuple[str, str]]] = [[] for _ in range(TOP_PADDING)]
        for r in range(max(len(text), len(logo))):
            row = list(text[r]) if r < len(text) else []
            if r < len(logo):
                row += [("", " " * (width() - LOGO_COLS - 5 - sum(len(t) for _, t in row)))] + logo[r]
            rows.append(row)
        rows.append([])
        return rows

    def header_text(self) -> list[Text]:
        """The header frozen, for printing the session into the terminal at exit."""
        out = []
        for row in self.header_rows(theta=0.0):
            line = Text()
            for style, chunk in row:
                line.append(chunk, style=rich_style(style))
            out.append(line)
        return out

    # the ledger

    def user(self, text: str) -> None:
        self.gap()
        self.out(hanging(Text("›", style=f"bold {self.st.accent}"), Text(terminal_safe(text), style=INK), 2))
        self.out("")

    def command(self, cmd: str, arg: str = "") -> None:
        """A slash command, kept in the conversation so it reads why something appeared."""
        self.gap()
        self.out(f" [{DIM}]›[/] [{self.st.accent}]{escape(cmd)}[/]" + (f" [{INK_SOFT}]{escape(arg)}[/]" if arg else ""))

    def run_line(self, run_id: str, mode: str | None, prompt: str = "") -> None:
        mode = mode or self.st.mode
        # In engineer mode the user typed only what should change: the line names the run it changes.
        about = f" · {first_words(prompt, max(10, width() - len(run_id) - 24))}" if prompt and mode == self.st.mode == "engineer" else ""
        self.out(f"   [{DIM}]run {escape(run_id)} · {escape(mode)}{escape(about)}[/]")
        self.out("")

    def note(self, text: str) -> None:
        """Real reasoning, when a model shares it: set in the margin."""
        self.out(f"      [{HAIRLINE}]┊[/] [italic {DIM}]“{escape(text)}”[/]")

    def step(self, verb: str, target: str, kind: str = "other", path: Path | None = None, url: str | None = None) -> None:
        st = self.st
        st.step += 1
        tint = KIND_TINT.get(kind, PASTEL_OTHER)
        # One line per step: a target that wrapped would start again at the left edge, under the numbers.
        room = max(10, width() - INDENT - 2)
        target = target if len(target) <= room else target[: room - 1] + "…"
        shown = link(target, path) if path else link(target, url) if url else escape(target)
        self.out(f" [{tint}]*[/] [{DIM}]{st.step:02d}[/]  [bold {tint}]{escape(verb):<{VERB_COL}}[/] [{INK_SOFT}]{shown}[/]")

    def receipt(self, lines: list[str], error: bool = False) -> None:
        room = max(20, width() - INDENT - 4)

        def block(rows: list[str], more: int, cut: bool) -> Group:
            texts = []
            for i, line in enumerate(rows):
                line = terminal_safe(readable(line))
                body = Text(line if not cut or len(line) <= room else line[: room - 1] + "…", style=PINK if error else DIM)
                RECEIPT_HL.highlight(body)
                texts.append(Text.assemble(" " * INDENT, ("└ " if i == 0 else "  ", HAIRLINE), body))
            if more:
                texts.append(Text.assemble(" " * (INDENT + 2), (f"+{more} lines · ctrl+o full output", DIM)))
            return Group(*texts)

        # Browser tools answer in markdown; their heading marks are noise in a receipt.
        lines = [re.sub(r"^#+\s+", "", line.rstrip()) for line in lines if line.strip()] or ["done"]
        more = max(0, len(lines) - OUTPUT_PREVIEW)
        self.fold(more > 0)
        # The full copy is only styled if ctrl+o asks for it: tool output can run to thousands of lines.
        self.out(block(lines[:OUTPUT_PREVIEW], more, cut=True), Deferred(lambda: block(lines, 0, cut=False)))

    def workspace(self, folder: Path, copy: Path | None) -> None:
        """Where a verified client's files are, absolute so a click opens them; a long path wraps under itself."""
        rows = [("in", folder), ("copy", copy)] if copy else [("in", folder)]
        for label, path in rows:
            mark = Text.from_markup(f"[{HAIRLINE}]└[/] [{DIM}]{label}[/]")
            self.out(Padding(hanging(mark, Text.from_markup(f"[{INK_SOFT}]{link(str(path), path)}[/]"), len(label) + 2), (0, 0, 0, INDENT)))

    def docs_ready(self, path: Path) -> None:
        body = Text.from_markup(f"[bold {INK}]{link(path.name, path)}[/] [italic {PINK}]documentation ready[/]")
        self.out(Padding(hanging(Text("*", style=self.st.accent), body, 1), (0, 0, 0, 1)))

    def copied(self, folder: Path) -> None:
        mark = Text("copied to", style=DIM)
        self.out(Padding(hanging(mark, Text.from_markup(f"[{INK_SOFT}]{link(str(folder), folder)}[/]"), len("copied to")), (0, 0, 0, 3)))

    def code(self, source: str, language: str) -> None:
        """Written code, previewed from its first definition; ctrl+o shows all of it."""
        total = source.count("\n") + 1
        first = first_definition(source)
        self.fold(total > CODE_PREVIEW)
        preview = Syntax(
            source, language, theme=CODE_THEME, line_numbers=True, line_range=(first, first + CODE_PREVIEW - 1), background_color="default"
        )
        full = Syntax(source, language, theme=CODE_THEME, line_numbers=True, background_color="default")
        parts: list[RenderableType] = [Padding(preview, (0, 0, 0, INDENT))]
        if total > CODE_PREVIEW:
            parts.append(Text.assemble(" " * (INDENT + 2), (f"+{total - CODE_PREVIEW} lines · ctrl+o full output", DIM)))
        self.out(Group(*parts), Padding(full, (0, 0, 0, INDENT)))

    def diff(self, removed: str, added: str, language: str) -> None:
        def code_line(line: str) -> Text:
            text = Syntax(line, language, theme=CODE_THEME, background_color="default").highlight(line)
            text.rstrip()
            return text

        old, new = removed.splitlines(), added.splitlines()
        rows = [Text.assemble(" " * INDENT, ("- ", f"bold {PINK}"), code_line(line)) for line in old]
        rows += [Text.assemble(" " * INDENT, ("+ ", f"bold {MINT}"), code_line(line)) for line in new]
        shown = [row.copy() for row in rows[: OUTPUT_PREVIEW * 2]]
        for row in shown:
            row.no_wrap, row.overflow = True, "ellipsis"  # a wrapped line would start again at the left edge; ctrl+o keeps it whole
        if len(rows) > len(shown):
            self.fold()
            shown.append(Text.assemble(" " * (INDENT + 2), (f"+{len(rows) - len(shown)} lines · ctrl+o full output", DIM)))
        self.out(Group(*shown), Group(*rows))

    def message(self, text: str) -> None:
        grid = Table.grid(padding=(0, 1))
        grid.add_column(width=2, justify="right")
        grid.add_column(max_width=min(96, width() - 4))
        grid.add_row(f"[{self.st.accent}]¶[/]", AgentMarkdown(text, code_theme=CODE_THEME))
        self.gap()
        self.out(grid)
        self.out("")

    def plan(self, todos: list[dict[str, Any]]) -> None:
        """The agent's task list, in any SDK's shape: Claude's content and activeForm, Claude's task subject,
        a plan's step, statuses such as Cursor's inProgress."""
        marks = {"completed": "✓", "in_progress": "›", "pending": "○", "cancelled": "✗"}
        rows = []
        for t in todos[:12]:
            raw = re.sub(r"[\s_-]", "", str(t.get("status") or "pending")).lower()
            status = PLAN_STATUSES.get(raw, "pending")
            text = (t.get("activeForm") if status == "in_progress" else None) or next(
                (t[k] for k in ("content", "subject", "step", "description", "title", "text") if t.get(k)), ""
            )
            color = MINT if status == "completed" else INK if status == "in_progress" else DIM
            rows.append(Text.assemble(" " * INDENT, (f"{marks.get(status, '·')} ", color), (terminal_safe(str(text))[:90], color)))
        self.out(Group(*rows))

    def card(self, path: Path, lines_written: int, language: str) -> None:
        """The run's receipt as a boarding pass: the client on the left, a perforated stub with the run's model."""
        st = self.st
        lang = LANGUAGE_NAMES.get(language, language)
        main = [
            (f"[{st.accent}]*[/] [bold {INK}]{link(path.name, path)}[/] [italic {PINK}]ready[/]", f"* {path.name} ready"),
            (f"  [{INK_SOFT}]{lang} · {lines_written} lines[/]", f"  {lang} · {lines_written} lines"),
            (f"  [{DIM}]{k(st.tokens)} tokens · {money(st.run_cost)}[/]", f"  {k(st.tokens)} tokens · {money(st.run_cost)}"),
        ]
        model, effort, sdk = st.live_model_label, st.run_effort, st.run_sdk or st.sdk
        stub = [
            (f"[{INK_SOFT}]{escape(model)}[/]", model),
            (f"[{DIM}]effort {effort}[/]", f"effort {effort}") if effort else (f"[{DIM}]{sdk}[/]", sdk),
            (f"[{DIM}]{st.elapsed()}[/]", st.elapsed()),
        ]
        main_w = max(len(plain) for _, plain in main) + 4
        stub_w = max(len(plain) for _, plain in stub) + 4
        legend = " client "
        top = f"╭─[{DIM}]{legend}[/][{HAIRLINE}]{'─' * (main_w - len(legend) - 1)}┬{'─' * stub_w}╮"
        lines = [f" [{HAIRLINE}]{top}[/]"]
        for (m, mp), (t, tp) in zip(main, stub, strict=True):
            lines.append(f" [{HAIRLINE}]│[/]  {m}{' ' * (main_w - 2 - len(mp))}[{HAIRLINE}]┊[/]  {t}{' ' * (stub_w - 2 - len(tp))}[{HAIRLINE}]│[/]")
        lines += [f" [{HAIRLINE}]╰{'─' * main_w}┴{'─' * stub_w}╯[/]"]
        self.gap()
        self.out("\n".join(lines))
        self.out("")
        st.last_client = st.last_client if self._left() else path

    def run_details(self, run: dict[str, Any]) -> None:
        """A past run picked in /history: when and how it ran, what it cost, where its client is."""
        usage = run.get("usage") or {}
        cost = recorded_cost(usage) or 0
        tokens = usage_tokens(usage)  # the count the client card showed for this run
        when = str(run.get("timestamp", ""))[:16].replace("T", " ")
        facts = " · ".join(x for x in (when, model_label(run.get("model")) if run.get("model") else "", run.get("mode") or "") if x)
        spend = " · ".join(x for x in (money(cost) if cost else "", f"{k(tokens)} tokens" if tokens else "") if x)
        script = (run.get("paths") or {}).get("script_path")
        lines = [f" [{self.st.accent}]*[/] [bold {INK}]{escape(str(run.get('run_id', '')))}[/]  [{DIM}]{escape(facts)}[/]"]
        lines.append(f"   [{HAIRLINE}]└[/] [{INK_SOFT}]{escape(first_words(str(run.get('prompt') or ''), 200))}[/]")
        if spend or script:
            client = link(Path(script).name, Path(script)) if script and Path(script).exists() else "no client"
            lines.append(f"     [{DIM}]{escape(spend) + ' · ' if spend else ''}[/][{INK_SOFT}]{client}[/]")
        self.out("\n".join(lines))

    def event(self, key: str, old: str, new: str, note: str = "") -> None:
        """A settings change, set apart from the conversation: ◇ model  sonnet 5.5 → opus 5.5."""
        tail = f"  [{DIM}]· {escape(note)}[/]" if note else ""
        self.out(f"   [{AMBER}]◇[/] [{INK_SOFT}]{escape(key)}[/]  [{DIM}]{escape(old)} →[/] [bold {INK}]{escape(new)}[/]{tail}")

    def help(self, modes: dict[str, str], commands: dict[str, str], keys: tuple[tuple[str, str], ...]) -> None:
        """/help: what rae does, then its modes, commands and keys, their names in one column."""
        accent = self.st.accent
        about = (
            "rae turns a website into an API client. Describe the API you want: the agent opens the site, "
            "reads the requests it makes, writes a client and runs it against the live site before it is done."
        )
        self.out(Padding(Text(about, style=INK_SOFT), (0, 0, 0, 3)))
        sections = [
            ("modes", "shift+tab switches", [(m, d, f"bold {accent}" if m == self.st.mode else INK) for m, d in modes.items()]),
            ("commands", "type / for the list", [(c, d, accent) for c, d in commands.items()]),
            ("keys", "", [(key, d, INK) for key, d in keys]),
        ]
        name_w = max(len(name) for _, _, rows in sections for name, _, _ in rows)
        for title, note, rows in sections:
            self.out("")
            self.out(f"   [bold {INK}]{title}[/]" + (f"  [{DIM}]· {note}[/]" if note else ""))
            grid = Table.grid(padding=(0, 2))
            grid.add_column(width=name_w)
            grid.add_column()
            for name, desc, style in rows:
                current = f"  [{accent}]●[/]" if title == "modes" and name == self.st.mode else ""
                grid.add_row(Text(name, style=style), Text.from_markup(f"[{DIM}]{escape(desc)}[/]{current}"))
            self.out(Padding(grid, (0, 0, 0, 5)))
        self.out("")
        self.out(f"   [{DIM}]docs[/]  [{INK_SOFT}]{link('reverseapi.dev/docs', 'https://reverseapi.dev/docs')}[/]")
        self.out("")

    def notice(self, text: str) -> None:
        self.out(Padding(Text(text, style=DIM), (0, 0, 0, 3)))

    def error(self, text: str) -> None:
        self.gap()
        self.out(hanging(Text("!", style=f"bold {PINK}"), Text(text, style=PINK), 4))
        self.out("")

    def question(self, text: str) -> None:
        self.gap()
        self.out(f" [bold {AMBER}]?[/] [{INK}]{escape(text)}[/]")

    def answer(self, text: str) -> None:
        self.out(f"      [{HAIRLINE}]┊[/] [{INK_SOFT}]{escape(text)}[/]")
        self.out("")

    def interrupted(self) -> None:
        self.out(f"      [{HAIRLINE}]┊[/] [{PINK}]interrupted[/] [{DIM}]· the partial capture is kept[/]")
        self.out("")

    # the bar








