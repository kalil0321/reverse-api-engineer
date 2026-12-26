"""Option types the commands share."""

from __future__ import annotations

import re
from typing import Any

import click

# Catch misspelled long options and the long dash an editor may insert.
_LONG_OPTION = re.compile(r"--|[-\u2013\u2014]{1,2}[A-Za-z][\w-]*")


class LazyModelChoice(click.ParamType):
    """The --model choices, imported only when the option is parsed or its help is shown."""

    name = "choice"

    def __init__(self) -> None:
        self._choice: click.ParamType | None = None

    def _load(self) -> click.ParamType:
        if self._choice is None:
            from ..engines.models import ModelChoice

            self._choice = ModelChoice()
        return self._choice

    def convert(self, value: Any, param: click.Parameter | None, ctx: click.Context | None) -> Any:
        return self._load().convert(value, param, ctx)

    def get_metavar(self, *args: Any, **kwargs: Any) -> str | None:
        return self._load().get_metavar(*args, **kwargs)

    def shell_complete(self, ctx: click.Context, param: click.Parameter, incomplete: str) -> list[Any]:
        return self._load().shell_complete(ctx, param, incomplete)


class Usd(click.ParamType):
    """A positive, finite amount."""

    name = "USD"

    def convert(self, value: Any, param: click.Parameter | None, ctx: click.Context | None) -> float:
        try:
            amount = float(value)
        except ValueError:
            amount = 0.0
        if not 0 < amount < float("inf"):
            self.fail(f"{value!r} is not an amount above 0", param, ctx)
        return amount


class Amount(click.FloatRange):
    """A number in a range, and a number: ``nan`` is in every range."""

    def convert(self, value: Any, param: click.Parameter | None, ctx: click.Context | None) -> Any:
        amount = super().convert(value, param, ctx)
        if amount != amount:
            self.fail(f"{value!r} is not a number", param, ctx)
        return amount


class Folder(click.ParamType):
    """A folder's name. An empty one is a variable the shell had no value for, not the default folder."""

    name = "FOLDER"

    def convert(self, value: Any, param: click.Parameter | None, ctx: click.Context | None) -> Any:
        if not value.strip():
            self.fail("it is empty", param, ctx)
        return value


class Command(click.Command):
    """Catch missing values before Click keeps only the last occurrence of an option."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        options = [param for param in self.params if isinstance(param, click.Option)]
        names = {name for option in options for name in (*option.opts, *option.secondary_opts)}
        names.update(ctx.help_option_names)
        with_value = {name: option for option in options if not option.is_flag and not option.count for name in option.opts}
        flags = names - with_value.keys()
        for name, value in zip(args, args[1:], strict=False):
            if name == "--":
                break
            if name.startswith("-") and len(name) > 2 and all(f"-{letter}" in flags for letter in name[1:-1]):
                name = f"-{name[-1]}"  # -yo is -y -o
            if name not in with_value:
                continue
            word, equals, _ = value.partition("=")
            long_form = equals or value.startswith(("--", "\u2013", "\u2014"))
            if value[:2] in names:
                word = value[:2]  # -m can have the whole model attached
            elif not long_form or not _LONG_OPTION.fullmatch(word):
                continue
            full = max(with_value[name].opts, key=len)
            raise click.UsageError(
                f"Option {name!r} requires an argument. {word!r} looks like an option. "
                f"For a value starting with a dash, write {full}=-name.",
                ctx,
            )
        return super().parse_args(ctx, args)
