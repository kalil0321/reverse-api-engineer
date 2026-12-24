"""A GraphQL document with its literals replaced by placeholders."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .shaper import Shaper


_GRAPHQL_NAME = re.compile(r"[_A-Za-z][_0-9A-Za-z]*")

_OPERATIONS = ("query", "mutation", "subscription")


def _tokens(document: str) -> list[tuple[str, str]] | None:
    """A GraphQL document's tokens, or None when it does not lex: an unterminated string, a stray character."""
    tokens: list[tuple[str, str]] = []
    i, n = 0, len(document)
    while i < n:
        c = document[i]
        if c in " \t\n\r,﻿":
            i += 1
        elif c == "#":
            # A comment ends at a line terminator, \r alone included.
            ends = [e for e in (document.find("\n", i), document.find("\r", i)) if e >= 0]
            i = min(ends) if ends else n
        elif document.startswith("...", i):
            tokens.append(("punct", "..."))
            i += 3
        elif c in "!$&()[]{}:=@|":
            tokens.append(("punct", c))
            i += 1
        elif c == "_" or (c.isascii() and c.isalpha()):
            j = i + 1
            while j < n and (document[j] == "_" or (document[j].isascii() and document[j].isalnum())):
                j += 1
            tokens.append(("name", document[i:j]))
            i = j
        elif c == "-" or (c.isascii() and c.isdigit()):
            j = i + 1 if c == "-" else i
            start = j
            while j < n and document[j].isascii() and document[j].isdigit():
                j += 1
            if j == start:
                return None
            if j < n and document[j] == ".":
                j += 1
                while j < n and document[j].isascii() and document[j].isdigit():
                    j += 1
            if j < n and document[j] in "eE":
                j += 1
                if j < n and document[j] in "+-":
                    j += 1
                while j < n and document[j].isascii() and document[j].isdigit():
                    j += 1
            tokens.append(("number", ""))
            i = j
        elif document.startswith('"""', i):
            j = i + 3
            while True:
                end = document.find('"""', j)
                if end < 0:
                    return None
                if document[end - 1] == "\\":  # \""" is an escaped triple quote inside a block string
                    j = end + 3
                    continue
                break
            tokens.append(("string", ""))
            i = end + 3
        elif c == '"':
            j = i + 1
            while j < n and document[j] != '"':
                if document[j] in "\n\r":
                    return None
                j += 2 if document[j] == "\\" else 1
            if j >= n:
                return None
            tokens.append(("string", ""))
            i = j + 1
        else:
            return None
    return tokens


class _GraphQL:
    """A GraphQL document rebuilt from its tokens: names kept when they read as structure, every literal in a value
    position (arguments, variable defaults, list and object values) replaced by a placeholder of its kind."""

    def __init__(self, tokens: list[tuple[str, str]], shaper: Shaper) -> None:
        self.t, self.i, self.shaper = tokens, 0, shaper
        self.out: list[str] = []
        self.renamed: dict[str, str] = {}
        self.operations: list[str] = []

    def name(self, text: str) -> str:
        if self.shaper.safe(text) and _GRAPHQL_NAME.fullmatch(text):
            return text
        return self.renamed.setdefault(text, f"_name{len(self.renamed) + 1}")

    def at(self, k: int = 0) -> tuple[str, str]:
        if self.i + k >= len(self.t):
            raise ValueError("unexpected end")
        return self.t[self.i + k]

    def expect(self, text: str) -> None:
        if self.at()[1] != text:
            raise ValueError(f"expected {text}")
        self.i += 1

    def value(self) -> str:
        kind_, text = self.at()
        self.i += 1
        if text == "$":
            k, var = self.at()
            if k != "name":
                raise ValueError("a variable has a name")
            self.i += 1
            return "$" + self.name(var)
        if kind_ == "string":
            return '"<string>"'
        if kind_ == "number":
            return "0"
        if kind_ == "name":
            return "null" if text == "null" else "false" if text in ("true", "false") else "ENUM"
        if text == "[":
            items = []
            while self.at()[1] != "]":
                items.append(self.value())
            self.i += 1
            return "[" + " ".join(items) + "]"
        if text == "{":
            fields = []
            while self.at()[1] != "}":
                k, field = self.at()
                if k != "name":
                    raise ValueError("an object field has a name")
                self.i += 1
                self.expect(":")
                fields.append(f"{self.name(field)}: {self.value()}")
            self.i += 1
            return "{" + ", ".join(fields) + "}"
        raise ValueError("not a value")

    def arguments(self) -> str:
        self.expect("(")
        parts = []
        if self.at()[1] == "$":
            while self.at()[1] != ")":
                self.expect("$")
                k, var = self.at()
                if k != "name":
                    raise ValueError("a variable has a name")
                self.i += 1
                self.expect(":")
                type_ = []
                while self.at()[0] == "name" or self.at()[1] in ("[", "]", "!"):
                    k, text = self.at()
                    type_.append(self.name(text) if k == "name" else text)
                    self.i += 1
                default = ""
                if self.at()[1] == "=":
                    self.i += 1
                    default = " = " + self.value()
                parts.append(f"${self.name(var)}: {''.join(type_)}{default}{self.directives()}")
        else:
            while self.at()[1] != ")":
                k, arg = self.at()
                if k != "name":
                    raise ValueError("an argument has a name")
                self.i += 1
                self.expect(":")
                parts.append(f"{self.name(arg)}: {self.value()}")
        self.i += 1
        return "(" + ", ".join(parts) + ")"

    def directives(self) -> str:
        out = ""
        while self.i < len(self.t) and self.at()[1] == "@":
            self.i += 1
            k, name = self.at()
            if k != "name":
                raise ValueError("a directive has a name")
            self.i += 1
            out += " @" + self.name(name)
            if self.i < len(self.t) and self.at()[1] == "(":
                out += self.arguments()
        return out

    def document(self) -> str:
        first = self.t[0] if self.t else ("", "")
        if not (first[1] == "{" or (first[0] == "name" and first[1] in (*_OPERATIONS, "fragment"))):
            raise ValueError("not a GraphQL document")
        if self.t[-1][1] != "}":
            raise ValueError("a GraphQL document ends with a selection set")  # so "query alice" from a search box is text
        depth = 0
        while self.i < len(self.t):
            k, text = self.at()
            if text == "(":
                arguments = self.arguments()
                if self.out:
                    self.out[-1] += arguments
                else:
                    self.out.append(arguments)
                continue
            if text == "@":
                self.out.append(self.directives().strip())
                continue
            self.i += 1
            if text == "$":
                raise ValueError("a variable outside arguments")
            if text == "{":
                depth += 1
            elif text == "}":
                depth -= 1
                if depth < 0:
                    raise ValueError("unbalanced braces")
            if k == "name":
                if depth == 0 and text in _OPERATIONS and self.i < len(self.t) and self.at()[0] == "name":
                    self.operations.append(self.name(self.at()[1]))
                self.out.append(self.name(text))
            elif k in ("string", "number"):
                raise ValueError("a literal outside a value")
            else:
                self.out.append(text)
        if depth != 0:
            raise ValueError("unbalanced braces")
        return " ".join(self.out)
