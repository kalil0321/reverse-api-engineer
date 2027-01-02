"""The clients a run wrote: their languages, where they are and the command that runs them."""

from __future__ import annotations

import re
import stat
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from ..paths import get_base_output_dir

if TYPE_CHECKING:
    from .session import SessionManager

# One entry per supported output language. BaseEngineer's extension map is
# built from this, and discover_scripts()/build_script_commands() key off the
# extensions, so adding a language here is the single required registration.
OUTPUT_LANGUAGE_EXTENSIONS = {
    "python": ".py",
    "javascript": ".js",
    "typescript": ".ts",
    "go": ".go",
    "java": ".java",
    "csharp": ".cs",
    "php": ".php",
    "ruby": ".rb",
    "c": ".c",
    "powershell": ".psm1",
}

SCRIPT_EXTENSIONS = frozenset(OUTPUT_LANGUAGE_EXTENSIONS.values())


def preferred_client(folder: Path, run: dict[str, Any] | None) -> tuple[str, Path] | None:
    """The recorded client in this folder, otherwise its most recently written client."""
    paths = (run or {}).get("paths")
    recorded = paths.get("script_path") if isinstance(paths, dict) else None
    candidates = {name: folder / f"api_client{extension}" for name, extension in OUTPUT_LANGUAGE_EXTENSIONS.items()}
    # Local clients can be removed or replaced while the language is being selected.
    # Recheck the candidates before using their recorded path or modification time.
    files: list[tuple[str, Path, int]] = []
    for name, path in candidates.items():
        if not path.is_file():
            continue
        try:
            info = path.stat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        if isinstance(recorded, str) and path == Path(recorded):
            return name, path
        files.append((name, path, info.st_mtime_ns))
    chosen = max(files, key=lambda item: item[2], default=None)
    return (chosen[0], chosen[1]) if chosen else None


def client_language(run_id: str, output_dir: str | None) -> str | None:
    from ..paths import _validate_path_component
    from . import context

    _validate_path_component(run_id)
    folder = get_base_output_dir(output_dir) / "scripts" / run_id
    client = preferred_client(folder, context.session_manager.get_run(run_id))
    return client[0] if client else None


def skip_sync_path(relative_path: Path) -> bool:
    """Files and folders left out of the project copy."""
    name = relative_path.name
    if {"node_modules", ".venv", "venv", "__pycache__", ".cc-writes"} & set(relative_path.parts):
        return True
    return name.endswith(".tmp") or ".tmp." in name or (name.startswith(".") and name.endswith(".swp")) or name.startswith("~")


def history_search_key(value: str) -> str:
    """Match canonical Unicode spellings without changing the saved text or paths."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", value).casefold())


def resolve_run(identifier: str, session_manager: SessionManager, *, interactive: bool = True) -> dict:
    """The run with this ID, or the one whose prompt or folder name matches. Raises a ClickException when none does,
    or when several do and nobody can be asked."""
    import click

    # 1. Try exact run_id match
    run = session_manager.get_run(identifier)
    if run:
        return run

    # 2. Fuzzy match against prompt and folder names
    identifier_lower = identifier.lower()  # Keep the existing ASCII run_id match.
    needle = history_search_key(identifier)
    matches = []
    for run in session_manager.history:
        prompt = history_search_key(run.get("prompt") or "")
        run_id = run.get("run_id", "")
        # Also check the script folder name from paths
        script_path = run.get("paths", {}).get("script_path", "")
        folder_name = Path(script_path).parent.name if script_path else ""

        if needle in prompt or needle in history_search_key(folder_name) or identifier_lower in run_id:
            matches.append(run)

    if not matches:
        raise click.ClickException(
            f"No run matching '{identifier}'. Use 'reverse-api-engineer list' to see available runs."
        )

    if len(matches) == 1:
        return matches[0]

    if not interactive:
        available = ", ".join(m.get("run_id", "") for m in matches)
        raise click.ClickException(
            f"Multiple runs match '{identifier}'; pass an exact run_id. Available: {available}"
        )

    import questionary

    choices = []
    for m in matches:
        prompt_preview = (m.get("prompt") or "")[:50]
        ts = (m.get("timestamp") or "")[:19]
        label = f"{m['run_id']}  {ts}  {prompt_preview}"
        choices.append(questionary.Choice(title=label, value=m))

    selected = questionary.select(
        f"Multiple runs match '{identifier}':",
        choices=choices,
    ).ask()

    if selected is None:
        raise click.Abort()

    return cast(dict[str, Any], selected)


def discover_scripts(run_id: str, output_dir: str | None = None, run_metadata: dict | None = None) -> list[Path]:
    """The clients in a run's folder, in any language: the folder the run recorded, else the configured one.
    Raises a ValueError for a run ID that is not one."""
    # Validate run_id (same rules as get_scripts_dir)
    if not run_id:
        raise ValueError("run_id cannot be empty")
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", run_id):
        raise ValueError(f"Invalid run_id: {run_id}")
    if len(run_id) > 64:
        raise ValueError(f"run_id too long: {len(run_id)} characters (max 64)")

    # Try stored path from run metadata first
    scripts_dir = None
    if run_metadata:
        script_path = run_metadata.get("paths", {}).get("script_path", "")
        if script_path:
            stored_dir = Path(script_path).parent
            if stored_dir.exists():
                scripts_dir = stored_dir

    # Fall back to current output_dir
    if scripts_dir is None:
        base_dir = get_base_output_dir(output_dir)
        scripts_dir = base_dir / "scripts" / run_id

    if not scripts_dir.is_dir():
        return []

    # Support files, never the client. Folder names are not filtered: a parent may well be called target or bin.
    exclude_files = {"__init__.py", "cJSON.c", "cJSON.h"}

    scripts = [
        f
        for f in scripts_dir.iterdir()
        if f.is_file() and f.suffix in SCRIPT_EXTENSIONS and f.name not in exclude_files
    ]

    return sorted(scripts, key=lambda p: p.name)


def build_script_commands(script: Path, script_args: tuple[str, ...] = ()) -> tuple[list[list[str]], str]:
    """The commands that run a client not written in Python, in order, and the program they need on PATH.

    Run them from the script's folder. Maven gets a relative pom.xml, which keeps user folder names out of Windows
    batch arguments. Raises a ValueError for an unknown extension, or for arguments to a Java client, whose pom fixes them.
    """
    # Resolve before building argv: callers run these with cwd=script.parent,
    # and a relative script path (from a relative output_dir) would otherwise
    # be re-resolved by the child against that new cwd and fail to start.
    script = script.resolve()
    d = script.parent
    suffix = script.suffix
    if suffix == ".js":
        return [["node", str(script), *script_args]], "node"
    if suffix == ".ts":
        return [["npx", "tsx", str(script), *script_args]], "npx"
    if suffix == ".go":
        return [["go", "run", str(script), *script_args]], "go"
    if suffix == ".java":
        if script_args:
            raise ValueError(
                "script arguments are not supported for Java clients: "
                "mvn exec:exec's program arguments are fixed in the pom.xml"
            )
        return [["mvn", "-q", "-f", "pom.xml", "compile", "exec:exec"]], "mvn"
    if suffix == ".cs":
        cmd = ["dotnet", "run", "--project", str(d / "ApiClient.csproj")]
        if script_args:
            cmd += ["--", *script_args]
        return [cmd], "dotnet"
    if suffix == ".php":
        return [["php", str(script), *script_args]], "php"
    if suffix == ".rb":
        return [["ruby", str(script), *script_args]], "ruby"
    if suffix == ".c":
        binary = d / script.stem
        compile_cmd = ["cc", str(script)]
        cjson = d / "cJSON.c"
        if cjson.exists():
            compile_cmd.append(str(cjson))
        compile_cmd += ["-lcurl", "-o", str(binary)]
        return [compile_cmd, [str(binary), *script_args]], "cc"
    if suffix == ".psm1":
        # The generated example is bound to api_client.psm1, not an arbitrary module.
        if script.name != "api_client.psm1":
            raise ValueError("PowerShell execution only supports api_client.psm1 with its companion Example.ps1")
        if script_args:
            raise ValueError(
                "script arguments are not supported for PowerShell clients: "
                "edit Example.ps1 or import api_client.psm1 and call its exported functions directly"
            )
        example = d / "Example.ps1"
        if not example.is_file():
            raise ValueError(f"cannot run {script.name}: companion Example.ps1 is missing")
        return [["pwsh", "-NoProfile", "-File", str(example)]], "pwsh"
    raise ValueError(f"unsupported script type: {script.name}")
