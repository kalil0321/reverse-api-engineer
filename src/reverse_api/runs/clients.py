"""The clients a run wrote: their languages, where they are and the command that runs them."""

from __future__ import annotations

import re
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


def resolve_run(identifier: str, session_manager: SessionManager, *, interactive: bool = True) -> dict:
    """Resolve a run by exact ID or fuzzy prompt/folder name match.

    Args:
        identifier: Run ID (12-char hex) or search term to fuzzy match
        session_manager: SessionManager instance to search history

    Returns:
        The matching run dict

    Raises:
        click.ClickException: If no match or if multiple matches are found in
            non-interactive mode.
    """
    import click

    # 1. Try exact run_id match
    run = session_manager.get_run(identifier)
    if run:
        return run

    # 2. Fuzzy match against prompt and folder names
    identifier_lower = identifier.lower()
    matches = []
    for run in session_manager.history:
        prompt = (run.get("prompt") or "").lower()
        run_id = run.get("run_id", "")
        # Also check the script folder name from paths
        script_path = run.get("paths", {}).get("script_path", "")
        folder_name = Path(script_path).parent.name if script_path else ""

        if identifier_lower in prompt or identifier_lower in folder_name.lower() or identifier_lower in run_id:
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
    """Find all runnable generated scripts in a run's script directory.

    Tries the stored script path from run metadata first, then falls back
    to the current output_dir config.

    Args:
        run_id: The run identifier
        output_dir: Optional custom output directory
        run_metadata: Optional run dict with paths.script_path to resolve from

    Returns:
        Sorted list of script Paths in any supported output language
        (excludes build/venv directories and support files like __init__.py
        and the vendored cJSON sources)

    Raises:
        ValueError: If run_id contains invalid characters
    """
    # Validate run_id (same rules as get_scripts_dir)
    if not run_id:
        raise ValueError("run_id cannot be empty")
    if not re.match(r"^[a-zA-Z0-9_-]+$", run_id):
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

    if not scripts_dir.exists():
        return []

    # Support files that share a script extension but are never the client
    # itself: package markers and the vendored cJSON library (C output).
    # Build/venv directories (__pycache__, .venv, node_modules, bin, obj,
    # target) need no explicit filter: iterdir() doesn't recurse, and
    # matching names in *parent* components (e.g. a custom output_dir under
    # /tmp/target) must not exclude anything.
    exclude_files = {"__init__.py", "cJSON.c", "cJSON.h"}

    scripts = [
        f
        for f in scripts_dir.iterdir()
        if f.is_file() and f.suffix in SCRIPT_EXTENSIONS and f.name not in exclude_files
    ]

    return sorted(scripts, key=lambda p: p.name)


def build_script_commands(script: Path, script_args: tuple[str, ...] = ()) -> tuple[list[list[str]], str]:
    """Build the subprocess command(s) that run a non-Python generated client.

    Python clients are executed by the caller's shared-venv flow and are not
    handled here. Run commands with cwd=script.parent so relative artifacts (cookie jars,
    build output) land next to the script. Maven deliberately uses a relative
    pom.xml to keep user directory names out of Windows batch arguments.

    Args:
        script: Path to the client script (any supported non-.py extension)
        script_args: Extra arguments to pass through to the client

    Returns:
        (steps, tool): ordered argv lists to run (C compiles then executes,
        everything else is a single step) and the executable that must be on
        PATH for them to work.

    Raises:
        ValueError: For unsupported extensions, or script_args with a Java
            client (mvn exec's program arguments are fixed in the pom).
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
