"""Option types the commands share."""

from __future__ import annotations

import re
from typing import Any

import click

# Misspelled too, or with the long dash an editor puts for two short ones.
_LIKE_AN_OPTION_RE = re.compile(r"--|[-\u2013\u2014]{1,2}[A-Za-z][\w-]*(?:=.*)?", re.S)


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
    """A command whose options never take another option for their value: ``--url --dry-run`` would start a run."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        options = [param for param in self.params if isinstance(param, click.Option)]
        names = {name for option in options for name in (*option.opts, *option.secondary_opts)}
        with_value = {name for option in options if not option.is_flag and not option.count for name in option.opts}
        names.update(ctx.help_option_names)
        for name, value in zip(args, args[1:], strict=False):
            if name == "--":
                break
            if re.fullmatch("-[A-Za-z]{2,}", name) and not any(f"-{letter}" in with_value for letter in name[1:-1]):
                name = f"-{name[-1]}"  # -yo is -y -o
            # --isolated is left to start.swallowed, which isolates the run all the same.
            if name in with_value and value != "--isolated" and (value in names or _LIKE_AN_OPTION_RE.fullmatch(value)):
                raise click.UsageError(f"Option {name!r} requires an argument, and {value!r} is another option.", ctx)
        return super().parse_args(ctx, args)
