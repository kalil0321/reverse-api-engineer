"""Runs a command of the agent, and masks what it prints before the agent's program reads it.

    python -P -m reverse_api.privacy.shell --vault FILE [--all] -- PROGRAM ARGS...

For the engines that let rae change a command but not its answer. The program is usually the agent's shell:
``-- /bin/zsh -c 'the command'``. Its standard input, folder, environment and exit code stay its own; its two outputs
come out as one, in the order it wrote them. ``--all`` masks more, for a command that reads a recording.
"""

from __future__ import annotations

import codecs
import contextlib
import os
import re
import select
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

WITHHELD = "[rae could not check this output for credentials, so it is not shown]\n"
_NOT_RUN = "rae could not start checking this command's output for credentials, so the command was not run"
_CAPTURE_WORDS = (".har", "/har/", "/messages/")
_READ = 65_536
_QUIET, _LATEST = 0.15, 1.0
"""Seconds: output is shown once the command writes nothing more for a while, and no later than that when it never stops."""
_PARTIAL = 2.0
"""Seconds a line without its end waits: it may be a question, or a value of which the rest is on its way."""
_LARGE, _TOO_LONG = 4_000_000, 32_000_000
_SPACES = " \t\r\n\f\v"
_LINE_SHOWN = 20_000
"""How much of an unfinished line that is shown already tells what its rest is."""
_NEAR_LINES = 3
_TICK = 0.05


def shell_command(vault: Path, python: str = sys.executable) -> list[str]:
    """What goes before a program and its arguments."""
    return [python, "-P", "-m", "reverse_api.privacy.shell", "--vault", str(vault)]


def wrapped(command: str, before: list[str], shell: str = '"$0"') -> str:
    """A command of a POSIX shell, as one whose output is masked. ``before`` is from ``shell_command``; the shell that is
    given the result runs the command itself, in its place, unless another one is named."""
    more = ["--all"] if any(word in command for word in _CAPTURE_WORDS) else []
    return f"exec {shlex.join([*before, *more])} -- {shell} -c {shlex.quote(command)}"


def unwrapped(command: str) -> str:
    """The agent's own command, from what ``wrapped`` made of it."""
    if not is_wrapped(command):
        return command
    try:
        return shlex.split(command)[-1]
    except ValueError:  # Codex took what looks like a secret out of the command, a quote with it
        return command.partition(" -- ")[2].partition(" -c ")[2].strip("'\"")


def is_wrapped(command: str) -> bool:
    """Also with the shell that runs it in front: ``/bin/zsh -lc 'exec ...'``."""
    before = command.partition(" -- ")[0]
    return "exec " in before and " -m reverse_api.privacy.shell --vault " in before


def _last_word(text: str) -> int:
    """Where the last word starts, when more of it may come: not in ``Password: ``, ``[y/N]``, ``45%`` or ``waiting...``."""
    start = max(text.rfind(space) for space in _SPACES) + 1
    word = text[start:]
    ends = not word or word[-1] in ":?>])}!%" or word.endswith("..") or not any(c.isalnum() for c in word)
    return len(text) if ends else start


class _Output:
    """What the command prints, shown by pieces that end with a line where they can, and never inside a value.

    ``whole`` gives where to cut a text, up to a place, so that no known value is cut."""

    def __init__(self, mask: Callable[[str], str], whole: Callable[[str, int], int] = lambda _text, end: end) -> None:
        self._mask, self._whole = mask, whole
        self._decoder = codecs.getincrementaldecoder("utf-8")("surrogateescape")
        self._held, self._before = "", ""
        self._closing: re.Pattern[str] | None = None
        self._line = ""  # what is shown of a line whose rest is to come
        self._since = self._last = 0.0
        self._enough = _LARGE
        self._looked = False  # whether what is held was looked at since the command last wrote
        self._skips = self._gone = False

    def add(self, data: bytes) -> None:
        self._last = time.monotonic()
        self._since = self._since if self._held else self._last
        text = self._decoder.decode(data)
        if self._skips:  # the rest of a word that is not shown
            start = min((at for space in _SPACES if (at := text.find(space)) >= 0), default=len(text))
            text, self._skips = text[start:], start == len(text)
        self._held += text
        self._looked = False

    def show_what_is_due(self) -> None:
        now, end = time.monotonic(), self._held.rfind("\n") + 1
        large = len(self._held) > self._enough
        if self._looked or not self._held:
            return
        if large or now >= self._last + _PARTIAL:
            self._looked = True
            self._show_to(self._whole(self._held, _last_word(self._held)))
            self._enough = len(self._held) + _LARGE
            if len(self._held) > _TOO_LONG:  # one word: nothing tells where a value in it ends
                self._held, self._skips = "", True
                self._write(WITHHELD)
        elif end and (now >= self._last + _QUIET or now >= self._since + _LATEST):
            self._show_to(self._whole(self._held, end))
            self._since = now

    def show_all(self) -> None:
        self._show_to(len(self._held))

    def _show_to(self, end: int) -> None:
        from . import multipart

        ready, self._held = self._held[:end], self._held[end:]
        if not ready or self._gone:
            return
        if self._closing:
            closing = self._closing.search(self._line + ready)
            if not closing:
                self._line = (self._line + ready)[-_LINE_SHOWN:].rpartition("\n")[2]
                return
            ready = ready[closing.end() - len(self._line) :]
            self._closing, self._line = None, ""
        self._closing = multipart.unfinished(self._before + ready)
        if self._closing:
            self._before = self._line = ""
            self._write(multipart.WITHHELD + "\n")
            return
        try:
            shown = self._rest_of_line(ready) if self._line else self._lines(ready)
        except Exception:  # what it is about stays here, whatever went wrong
            shown = WITHHELD
        self._line = (self._line + ready)[-_LINE_SHOWN:].rpartition("\n")[2]
        self._write(shown)

    def _lines(self, text: str) -> str:
        lines = text.splitlines(keepends=True)
        if self._before:  # a name may have come before its value: this makes the value known
            self._mask(self._before + "".join(lines[:_NEAR_LINES]))
        self._before = "".join(lines[-_NEAR_LINES:])
        return self._mask(text)

    def _rest_of_line(self, text: str) -> str:
        """What follows the start of a line, masked with it: the start may hold the name of what follows."""
        self._before = "".join((self._line + text).splitlines(keepends=True)[-_NEAR_LINES:])
        whole, shown = self._mask(self._line + text), self._mask(self._line)
        return whole[len(os.path.commonprefix([whole, shown])) :]

    def _write(self, shown: str) -> None:
        try:
            sys.stdout.buffer.write(shown.encode("utf-8", "surrogateescape"))
            sys.stdout.buffer.flush()
        except OSError:  # nobody reads any more; the command goes on
            self._gone = True


def _show(source: int, output: _Output, running: Callable[[], bool]) -> None:
    """Drain the bytes already written when the command ends. Its background jobs may keep writing."""
    import array
    import fcntl
    import termios

    while running():
        if select.select([source], [], [], _TICK)[0]:
            if not (data := os.read(source, _READ)):
                output.show_all()
                return
            output.add(data)
        output.show_what_is_due()
    pending = array.array("i", [0])
    fcntl.ioctl(source, termios.FIONREAD, pending)
    left = pending[0]
    while left and (data := os.read(source, min(left, _READ))):
        output.add(data)
        left -= len(data)
    output.show_all()
    with contextlib.suppress(OSError):
        subprocess.Popen(["/bin/cat"], stdin=source, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def run(program: list[str], mask: Callable[[str], str], whole: Callable[[str, int], int]) -> int:
    """The exit code of the program, once what it printed is shown."""
    source, target = os.pipe()
    process = subprocess.Popen(program, stdout=target, stderr=target)
    os.close(target)
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda number, _frame: process.send_signal(number))
    signal.signal(signal.SIGINT, lambda *_: None)  # Ctrl+C in a terminal reaches the command by itself
    _show(source, _Output(mask, whole), lambda: process.poll() is None)
    code = process.wait()
    return code if code >= 0 else 128 - code


def main(args: list[str]) -> int:
    split = args.index("--") if "--" in args else len(args)
    options, program = args[:split], args[split + 1 :]
    try:
        from .masking import Masker
        from .printed import mask_for, options_for
        from .vault import Vault

        masker = Masker(Vault.open(Path(options[options.index("--vault") + 1])))
        hide = mask_for(masker, [*options, *options_for(program[-1] if program else "")])

        def mask(text: str) -> str:
            masker.vault.refresh()
            return hide(text)
    except Exception as error:
        print(f"{_NOT_RUN} ({type(error).__name__})", file=sys.stderr)
        return 1
    if "--pipe" in options:
        pipe = Path(options[options.index("--pipe") + 1])
        _show(sys.stdin.fileno(), _Output(mask, masker.vault.whole), pipe.exists)
        return 0
    try:
        return run(program, mask, masker.vault.whole)
    except OSError as error:
        print(f"{program[0]}: {error.strerror}", file=sys.stderr)
        return 127


if __name__ == "__main__":
    os._exit(main(sys.argv[1:]))
