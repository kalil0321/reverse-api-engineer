"""Option types the commands share."""

from __future__ import annotations

import math
import sys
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


class Count(click.ParamType):
    """A whole number from 1, up to ``most`` when there is one."""

    name = "number"

    def __init__(self, most: int | None = None) -> None:
        self.most = most

    def convert(self, value: Any, param: click.Parameter | None, ctx: click.Context | None) -> int:
        try:
            number = int(value)
        except ValueError:
            number = 0
        if number < 1 or (self.most and number > self.most):
            self.fail(f"please enter a whole number from 1 to {self.most}" if self.most else "please enter a positive number", param, ctx)
        return number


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
        if not math.isfinite(amount):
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
        options = [param for param in self.get_params(ctx) if isinstance(param, click.Option)]
        names = {name for option in options for name in (*option.opts, *option.secondary_opts)}
        with_value = {name: option for option in options if not option.is_flag and not option.count for name in option.opts}
        flags = names - with_value.keys()
        before_end = args[:args.index("--")] if "--" in args else args
        machine = flags.intersection(before_end, {"--json", "--json-stream", *(["--dry-run"] if self.name in ("agent", "engineer") else [])})
        words = iter(args)
        try:
            for name in words:
                if name == "--":
                    break
                if name.startswith("-") and len(name) > 2 and all(f"-{letter}" in flags for letter in name[1:-1]):
                    name = f"-{name[-1]}"  # -yo is -y -o
                if name in with_value and ((value := next(words, "")) in names or value.partition("=")[0] in with_value):
                    full = max(with_value[name].opts, key=len)
                    raise click.UsageError(f"Option {name!r} requires an argument. For a literal option, write {full}=-name.", ctx)
            return super().parse_args(ctx, args)
        except click.UsageError as error:
            if not machine:
                raise
            from ..output.payload import AGENT_JSON_SCHEMA_VERSION, _build_agent_payload, _build_engineer_payload, _write_json_stdout

            message = error.format_message()
            if self.name == "agent":
                payload = _build_agent_payload(None, prompt=None, url=None, error=message, error_kind_hint="misuse")
            elif self.name == "engineer":
                payload = _build_engineer_payload(None, run_id="", prompt=None, fresh=False, error=message, error_kind_hint="misuse")
            else:
                payload = {"schema_version": AGENT_JSON_SCHEMA_VERSION, "status": "error", "error": message, "error_kind": "misuse"}
            _write_json_stdout(sys.stdout, payload, json_stream="--json-stream" in machine)
            ctx.exit(error.exit_code)
