"""How this rae was installed, and the commands that update it or add the package of an agent."""

from __future__ import annotations

import importlib.util
import re
import shlex
import subprocess
import sys
import tomllib
from collections import defaultdict
from importlib import metadata
from pathlib import Path
from typing import Any

from .node import trusted_which

PACKAGE = "reverse-api-engineer"


class ByHand(Exception):
    """rae cannot change its own installation here; the message says what to do instead."""


def importable(module: str) -> bool:
    try:
        spec = importlib.util.find_spec(module)
    except ModuleNotFoundError:  # its parent package is missing
        return False
    except ValueError:  # loaded without a spec
        return True
    return spec is not None and spec.origin is not None  # a folder left empty by an uninstall has no origin


def updating() -> list[str]:
    """The command that updates this rae where it is."""
    distribution, prefix = _from_pypi("update it there"), Path(sys.prefix)
    if (prefix / "uv-receipt.toml").is_file():
        # Reinstalling the package also makes uv ask PyPI again: its cache can miss a release for ten minutes.
        command = ["uv", "tool", "upgrade", PACKAGE, "--reinstall-package", PACKAGE]
    elif (prefix / "pipx_metadata.json").is_file():
        command = ["pipx", "upgrade", "--include-injected", prefix.name]
    elif _of_uvx(prefix):
        raise ByHand(f"uvx started this rae without installing it: run `uvx {PACKAGE}@latest`")
    else:
        command = _with_pip(distribution, "update it", "--upgrade", _with_extras())
    return _runnable(command)


def adding(extra: str, package: str) -> list[str]:
    """The command that adds an extra, which brings ``package``, to this rae and keeps those it has."""
    distribution, prefix = _from_pypi(f"add its {extra} extra there, in a checkout with `uv sync --inexact --extra {extra}`"), Path(sys.prefix)
    wanted = f"{PACKAGE}[{extra}]"
    # Still recorded, it lost its files or is too old: an installer would say that it is there.
    again = version_of(package) is not None
    if (receipt := prefix / "uv-receipt.toml").is_file():
        command = [*_uv_tool_install(receipt, extra), *(["--reinstall-package", package] if again else [])]
    elif (prefix / "pipx_metadata.json").is_file():
        # A forced inject leaves the files as they are.
        how = ["runpip", prefix.name, "install", "--force-reinstall"] if again else ["inject", prefix.name]
        command = ["pipx", *how, _requirement(extra, package)]
    elif _of_uvx(prefix):
        raise ByHand(f"uvx started this rae without installing it: run `{_typed(['uvx', '--from', wanted, PACKAGE])}`")
    else:
        command = _with_pip(distribution, f"add {wanted}", *(["--force-reinstall", _requirement(extra, package)] if again else [wanted]))
    return _runnable(command)


def by_hand(extra: str, package: str) -> str | None:
    """What to do where rae cannot add the package itself."""
    try:
        adding(extra, package)
    except ByHand as e:
        return str(e)
    return None


def how_to_add(extra: str, package: str) -> str:
    return by_hand(extra, package) or f"run `{shown(adding(extra, package))}`"


def outdated(extra: str, package: str) -> bool:
    """Whether the package is older than this rae needs: pip and pipx leave behind one that rae once came with."""
    there = version_of(package)
    if there is None or version_of(PACKAGE) is None:
        return False
    oldest = re.search(r">=\s*([\d.]+)", _requirement(extra, package))
    return oldest is not None and _numbers(there) < _numbers(oldest[1])


def shown(command: list[str]) -> str:
    """The command to read or copy: an installer by its name, but this very Python by its path."""
    return _typed([command[0] if command[0] == sys.executable else Path(command[0]).name, *command[1:]])


def _typed(command: list[str]) -> str:
    if sys.platform == "win32":
        # cmd knows no single quotes, and takes a bare > for a file to write to.
        return " ".join(f'"{one}"' if "<" in one or ">" in one else subprocess.list2cmdline([one]) for one in command)
    return shlex.join(command)


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(map(int, re.findall(r"\d+", version)))


def version_of(name: str) -> str | None:
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None


def _from_pypi(otherwise: str) -> metadata.Distribution:
    distribution = metadata.distribution(PACKAGE) if version_of(PACKAGE) else None
    if distribution is None or distribution.read_text("direct_url.json"):
        raise ByHand(f"this rae was installed from a folder, a file or a repository, not from PyPI: {otherwise}")
    return distribution


def _of_uvx(prefix: Path) -> bool:
    return prefix.parent.name.startswith(("archive-v", "environments-v"))


def _with_pip(distribution: metadata.Distribution, purpose: str, *arguments: str) -> list[str]:
    if (distribution.read_text("INSTALLER") or "").strip() == "pip" and importlib.util.find_spec("pip"):
        return [sys.executable, "-P", "-m", "pip", "install", *arguments]
    by_uv = _typed(["uv", "pip", "install", "--python", sys.executable, *arguments])
    raise ByHand(f"{purpose} with the tool that manages {sys.prefix}, for example `{by_uv}`")


def _uv_tool_install(receipt: Path, extra: str) -> list[str]:
    """Installing again, since uv adds nothing to a tool. It forgets what the command does not repeat."""
    command: list[str] = []
    try:
        tool = tomllib.loads(receipt.read_text(encoding="utf-8"))["tool"]
        commands_from = {entry.get("from") for entry in tool.get("entrypoints", [])}
        for one in tool["requirements"]:
            name, own = one["name"], one["name"] == PACKAGE
            extras = sorted({*one.get("extras", []), *([extra] if own else [])})
            requirement = name + (f"[{','.join(extras)}]" if extras else "") + one.get("specifier", "")
            if set(one) - {"name", "extras", "specifier"}:
                raise ValueError(f"{name} does not come from an index")
            command += [requirement] if own else ["--with-executables-from" if name in commands_from else "--with", requirement]
        command += _uv_options(tool.get("options", {}))
        if others := set(tool) - {"requirements", "entrypoints", "options", "python"}:
            raise ValueError(f"unknown {others}")
    except (KeyError, OSError, TypeError, ValueError):
        plain = _typed(["uv", "tool", "install", f"{PACKAGE}[{extra}]"])
        raise ByHand(f"this rae was installed with options of its own: run `{plain}` with them again") from None
    return ["uv", "tool", "install", *command, *(["--python", str(tool["python"])] if "python" in tool else [])]


def _uv_options(options: dict[str, Any]) -> list[str]:
    """The options uv keeps for a tool, as its command line takes them."""
    flags = []
    for key, value in options.items():
        if value is True:
            flags.append(f"--{key}")
        elif key == "index":
            for one in value:
                usual = {"explicit": False, "format": "simple", "authenticate": "auto"}
                if any(one[key] != usual.get(key) for key in set(one) - {"name", "url", "default"}):
                    raise ValueError("an index the command line cannot describe")
                flags += ["--default-index" if one.get("default") else "--index", f"{one['name']}={one['url']}" if "name" in one else one["url"]]
        elif key == "exclude-newer-span":
            flags[flags.index("--exclude-newer") + 1] = value  # a delay, which uv keeps next to the date it gave
        elif isinstance(value, str):
            flags += [f"--{key}", value]
        elif isinstance(value, list) and all(isinstance(one, str) for one in value):
            flags += [part for one in value for part in (f"--{key}", one)]
        else:
            raise ValueError(f"unknown {key}")
    return flags


def _runnable(command: list[str]) -> list[str]:
    if sys.platform == "win32":
        raise ByHand(f"Windows does not let a running program be replaced: run `{_typed(command)}`")
    found = command[0] if command[0] == sys.executable else trusted_which(command[0])
    if found is None:
        raise ByHand(f"{command[0]} installed this rae but is not on your PATH: run `{shlex.join(command)}` once it is")
    return [found, *command[1:]]


def _requirements() -> dict[str, list[str]]:
    """What each extra installs, by the extra's name."""
    extras: dict[str, list[str]] = defaultdict(list)
    for requirement in metadata.requires(PACKAGE) or []:
        if found := re.match(r"([^;]+);.*\bextra == ['\"]([\w-]+)['\"]", requirement):
            extras[found[2]].append(found[1].strip())
    return extras


def _requirement(extra: str, package: str) -> str:
    return next((one for one in _requirements()[extra] if one.startswith(package)), package)


def _with_extras() -> str:
    """The package with the extras in use: pip leaves the packages of an extra behind when it is not named."""
    names = {extra: [re.split(r"[^\w.-]", one)[0] for one in needed] for extra, needed in _requirements().items()}
    used = sorted(extra for extra, needed in names.items() if all(version_of(name) for name in needed))
    return f"{PACKAGE}[{','.join(used)}]" if used else PACKAGE
