"""Option types the commands share."""

from __future__ import annotations

from typing import Any

import click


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
    """A folder that is there, or can be made."""

    name = "FOLDER"

    def convert(self, value: Any, param: click.Parameter | None, ctx: click.Context | None) -> Any:
        from ..inputs import folder_problem

        if problem := folder_problem(value):
            self.fail(f"{value!r} cannot be used: {problem}", param, ctx)
        return value
