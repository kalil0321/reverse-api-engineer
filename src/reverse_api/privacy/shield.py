"""Stands between the agent and its browser's MCP server, and masks what the server answers.

    python -P -m reverse_api.privacy.shield --vault FILE [--recording DIR COPY] [--files DIR]
        [--temporary DIR] [--patience SECONDS] -- COMMAND...

Messages are one JSON object a line, each way. One that cannot be read is dropped, never passed on as it is.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sys
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any

from .capture import masked_copy
from .judging import holds_value, is_generated, is_written_out, names_a_credential
from .masking import Masker
from .outputs import NotMasked, Output, Outputs
from .server import PATIENCE, Server
from .sign_in import printed
from .vault import STAND_IN_RE, Vault, in_every_text, is_distinctive

_READS_STORAGE = ("cookie", "localstorage", "sessionstorage", "indexeddb")
_STORAGE_KEY_RE = re.compile(r"""(?i)\b(?:local|session)Storage\s*(?:\.\s*getItem\s*\(|\[|\.)\s*["'`]?([\w.$:-]{1,128})""")
_SCRIPT_WORD_RE = re.compile(r"[\w$-]{2,128}")
_READS_VALUE_RE = re.compile(r"""\.(?:value|content)\b|getAttribute\(\s*\\?["'`](?:value|content)\\?["'`]""")
# Chrome returns JSON in a fence, Playwright under a heading.
_RESULT_RE = re.compile(r'((?:```json|### Result|\A)\s*)("(?:[^"\\]|\\.)*"|[\[{].*?[}\]]|\d+)(?=\s*(?:```|###|\Z))', re.S)

# What Object.entries(localStorage), the cookies split at their "=" and cookieStore give, also inside a string.
_PAIR_RE = re.compile(
    r"""((?:\[\s{0,40}|\\{0,3}"name\\{0,3}":\s{0,4})\\{0,3}"([^"\s\\]{1,128})\\{0,3}",\s{0,40}(?:\\{0,3}"value\\{0,3}":\s{0,4})?\\{0,3}")"""
    r"""([^"\s\\]{6,8192})(?=\\{0,3}"\s{0,40}[\],}])"""
)
# A message's id, first or last in it, for one that cannot be read whole.
_ID_RE = re.compile(
    rb"""\A\s{0,8}\{\s{0,8}(?:"jsonrpc"\s{0,8}:\s{0,8}"2\.0"\s{0,8},\s{0,8})?"id"\s{0,8}:\s{0,8}(?P<first>\d{1,18}|"[^"\\]{1,128}")\s{0,8},"""
    rb"""|,\s{0,8}"id"\s{0,8}:\s{0,8}(?P<last>\d{1,18}|"[^"\\]{1,128}")\s{0,8}(?:,\s{0,8}"jsonrpc"\s{0,8}:\s{0,8}"2\.0"\s{0,8})?\}\s{0,8}\Z"""
)


class Shield:
    def __init__(
        self, masker: Masker, recording: tuple[Path, Path] | None = None, files: Path | None = None, temporary: Path | None = None
    ) -> None:
        self.masker, self.recording = masker, recording
        self.outputs = Outputs(masker, files, temporary)
        self._waited: set[Any] = set()
        self._calls: dict[Any, tuple[dict[str, Any], list[Output]]] = {}

    def asked(self, message: Any) -> None:
        """Remembers a call until its answer comes."""
        for one in message if isinstance(message, list) else [message]:
            if not isinstance(one, dict):
                continue
            if "method" in one and isinstance(one.get("id"), (int, str)):
                self._waited.add(one["id"])
            if one.get("method") == "tools/call" and isinstance(one.get("params"), dict):
                self._calls[one.get("id")] = one["params"], self.outputs.before(one["params"])
            elif isinstance(result := one.get("result"), dict) and isinstance(result.get("roots"), list):
                self.outputs.workspace(result["roots"])

    def answered(self, message: Any) -> Any:
        if isinstance(message, list):
            return [self.answered(one) for one in message]
        if not isinstance(message, dict):
            return message
        call, before = self._calls.get(message.get("id"), (None, [])) if "method" not in message else (None, [])
        given = json.dumps([call.get("name"), call.get("arguments")]).lower() if call else ""
        args = call.get("arguments") if call else None
        script = " ".join(v for v in args.values() if isinstance(v, str)) if isinstance(args, dict) else ""
        key = next((name for name in _STORAGE_KEY_RE.findall(script) if names_a_credential(name)), "")
        if call is not None:
            try:
                stored = (lambda text: self._storage_file(text, key)) if key else None
                unchecked = self.outputs.mask(before, message.get("result"), stored)
            except NotMasked as error:
                return _refused(
                    message.get("id"),
                    f"rae could not hide the credentials in a file this call wrote, so its answer is not shown: {error}. "
                    "Do not read that file. Ask again for the answer itself, or for a file with a name that is not taken",
                )
            if unchecked:
                _add(message, f"rae did not check this for credentials: {', '.join(unchecked)}. Do not read it, and ask for less instead.")
            if self.recording and str(call.get("name")).endswith("close") and self.recording[0].is_dir():
                masked_copy(*self.recording, self.masker)
        self._mask(message, given, key, script)
        return message

    def _mask(self, message: dict[str, Any], given: str, key_name: str, script: str) -> None:
        """Masks what carries the site's words. What the protocol goes by stays: ids, tokens of progress, cursors, tools."""
        held = [(holder, key) for holder, key in _carriers(message) if holder.get(key)]
        words = [holder[key] for holder, key in held]
        for word in words:
            for fields, url in printed(word) if isinstance(word, str) else ():
                self.masker.sign_ins.learn(fields, url)
        if any(word in given for word in _READS_STORAGE):
            for at, (holder, key) in enumerate(held):
                one = holder[key]
                if key_name and key == "structuredContent":
                    words[at] = self._storage_value(one, key_name)
                elif key == "text" and isinstance(one, str):
                    if key_name and not any(c.isspace() for c in one) and one[:1] not in ('"', "[", "{"):
                        words[at] = self.masker.vault.hide(one, key_name)
                    else:
                        shown = _RESULT_RE.sub(lambda m: self._result(m, key_name, _splits_cookies(given)), one)
                        words[at] = _PAIR_RE.sub(lambda m: m[1] + self._stored(m[3], m[2], named=True), shown)
                if key == "structuredContent" and _splits_cookies(given):
                    words[at] = self._cookies_apart(one)
        elif names := [word for word in _SCRIPT_WORD_RE.findall(script) if names_a_credential(word)]:
            for at, (_, key) in enumerate(held):
                if key in ("text", "structuredContent"):
                    words[at] = in_every_text(words[at], partial(self._read_alone, names=names, script=script, bare=key == "text"))
        for (holder, key), masked in zip(held, self.masker.json(words, cookies="cookie" in given), strict=True):
            holder[key] = masked

    def _read_alone(self, text: str, *, names: list[str], script: str, bare: bool) -> str:
        """An answer that is one value, which only the script names: ``document.querySelector("meta[name=csrf-token]").content``."""

        from_a_field, last = _READS_VALUE_RE.search(script) is not None, _SCRIPT_WORD_RE.findall(script)[-1]

        def holds(name: str, value: str) -> bool:
            return holds_value(name, value) if from_a_field else is_generated(value) or (name == last and is_written_out(name, value))

        def hidden(value: str) -> str:
            if value in script:  # value ? "filled" : "empty"
                return value
            name = next((name for name in names if holds(name, value)), None)
            return self.masker.vault.hide(value, name) if name else value

        def result(m: re.Match[str]) -> str:
            return m[1] + json.dumps(hidden(json.loads(m[2])), ensure_ascii=m[2].isascii()) if m[2].startswith('"') else m[0]

        alone = bare and not any(c.isspace() for c in text) and text[:1] not in ('"', "[", "{", "`")
        return hidden(text) if alone else _RESULT_RE.sub(result, text)

    def _cookies_apart(self, value: Any) -> Any:
        """The cookies a script made into an object: nothing but texts, unlike what holds them beside something else."""
        if isinstance(value, list):
            return [self._cookies_apart(one) for one in value]
        if not isinstance(value, dict):
            return value
        if all(isinstance(held, str) for held in value.values()) and not {"cookie", "cookies"} & {name.lower() for name in value}:
            return {name: self.masker.vault.hide(held, name) if is_distinctive(held) else held for name, held in value.items()}
        return {name: self._cookies_apart(held) for name, held in value.items()}

    def _storage_value(self, value: Any, key: str) -> Any:
        if isinstance(value, dict):
            return {k: self._storage_value(v, key) for k, v in value.items()}
        if isinstance(value, list):
            return [self._storage_value(v, key) for v in value]
        if isinstance(value, str) or type(value) is int:
            return self.masker.vault.hide(str(value), key)
        return value

    def _storage_file(self, text: str, key: str) -> str:
        try:
            data = json.loads(text)
        except ValueError:
            return self.masker.vault.hide(text, key)
        return json.dumps(self._storage_value(data, key))

    def _result(self, match: re.Match[str], key: str, cookies: bool) -> str:
        lead, text = match.groups()
        if text.startswith('"'):
            return lead + '"' + self._stored(text[1:-1], key) + '"'
        if cookies and not key:
            with contextlib.suppress(ValueError):
                data = json.loads(text)
                return lead + json.dumps(shown) if (shown := self._cookies_apart(data)) != data else match[0]
        if not key:
            return match[0]
        return lead + (self.masker.vault.hide(text, key) if text.isdigit() else self._storage_file(text, key))

    def _stored(self, value: str, key: str, *, named: bool = False) -> str:
        """A stored value beside its name or read alone."""
        plain = json.loads(f'"{value}"') if "\\" in value else value
        if STAND_IN_RE.search(plain):
            return value
        if is_distinctive(plain):
            return self.masker.vault.hide(plain, key if named else "stored")
        if names_a_credential(key) and (named or holds_value(key, plain) or not any(c.isspace() for c in plain)):
            return self.masker.vault.hide(plain, key)
        return value

    def line(self, line: bytes) -> bytes | None:
        """The line the agent gets for one of the server. A request waits until there is one for it."""
        message: Any = None
        try:
            message = json.loads(line)
            shown = json.dumps(self.answered(message)).encode()
        except Exception as error:  # the message stays here, whatever went wrong
            print(f"rae: a message of the browser's server was dropped ({type(error).__name__})", file=sys.stderr, flush=True)
            return self._in_its_place(message, line)
        for asked in _ids(message):
            self._forget(asked)
        return shown

    def _in_its_place(self, message: Any, line: bytes) -> bytes | None:
        """An error the agent can act on, so that it does not wait for an answer that was dropped."""
        found = _ID_RE.search(line[:512]) or _ID_RE.search(line[-512:])
        ids = _ids(message) if message is not None else [json.loads(found["first"] or found["last"])] if found else []
        refused = [_refused(asked, "rae could not check this answer for credentials") for asked in ids if asked in self._waited]
        shown = json.dumps(refused if isinstance(message, list) else refused[0]).encode() if refused else None
        for asked in ids:
            self._forget(asked)
        return shown

    def _forget(self, asked: Any) -> None:
        self._waited.discard(asked)
        self._calls.pop(asked, None)


def _splits_cookies(given: str) -> bool:
    return "cookie" in given and any(word in given for word in ("split", "parse", "cookies.get"))


def _ids(message: Any) -> list[int | str]:
    """The requests a message answers."""
    ones = message if isinstance(message, list) else [message]
    return [one["id"] for one in ones if isinstance(one, dict) and "method" not in one and isinstance(one.get("id"), (int, str))]


def _add(message: dict[str, Any], note: str) -> None:
    result, error = message.get("result"), message.get("error")
    if isinstance(result, dict):
        result["content"] = [*_blocks(result.get("content")), {"type": "text", "text": note}]
    elif isinstance(error, dict):
        error["message"] = f"{error.get('message') or ''}\n{note}"


def _carriers(message: dict[str, Any]) -> Iterator[tuple[dict[str, Any], str]]:
    """Where a message holds the site's words, as a holder and a key."""
    params, result, error = (value if isinstance(value := message.get(key), dict) else {} for key in ("params", "result", "error"))
    yield from ((params, key) for key in ("data", "message", "reason", "systemPrompt"))
    yield from ((error, key) for key in ("message", "data"))
    yield result, "structuredContent"
    for holder in (params, result):
        blocks = _blocks(holder.get("content")) + _blocks(holder.get("contents")) + _blocks(holder.get("resources"))
        for turn in _blocks(holder.get("messages")):
            blocks += _blocks(turn.get("content"))
        for block in blocks:
            for one in (block, *_blocks(block.get("resource"))):
                yield one, "text"
                if "uri" in one:
                    yield from ((one, key) for key in ("uri", "name", "title", "description"))


def _blocks(value: Any) -> list[dict[str, Any]]:
    return [one for one in (value if isinstance(value, list) else [value]) if isinstance(one, dict)]


def _refused(asked: Any, why: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": asked, "error": {"code": -32603, "message": why}}


def main(args: list[str]) -> int:
    split = args.index("--")
    options, command = args[:split], args[split + 1 :]

    def given(name: str, more: int = 1) -> list[str]:
        return options[options.index(name) + 1 :][:more] if name in options else []

    vault = Path(given("--vault")[0])
    recording = [Path(path) for path in given("--recording", 2)]
    files, temporary = (Path(path[0]) if (path := given(name)) else None for name in ("--files", "--temporary"))
    patience = float(given("--patience")[0]) if "--patience" in options else PATIENCE
    if temporary:
        temporary.mkdir(parents=True, exist_ok=True, mode=0o700)
    shield = Shield(Masker(Vault.open(vault)), (recording[0], recording[1]) if recording else None, files, temporary)
    code = Server(command, shield.asked, shield.line, patience, temporary).serve()
    if temporary and not vault.exists():  # the run is over: its browser may have written after the folder was removed
        shutil.rmtree(temporary, ignore_errors=True)
        with contextlib.suppress(OSError):
            temporary.parent.rmdir()
    return code


if __name__ == "__main__":
    os._exit(main(sys.argv[1:]))
