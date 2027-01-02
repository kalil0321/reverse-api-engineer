"""`rae run`: a generated client run from its run's folder, in the shared venv for Python, for the terminal or as JSON."""

from __future__ import annotations

import codecs
import io
import os
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from threading import Thread
from typing import Any

import click
from rich.console import Console

from ..output.payload import CliEventEmitter, _build_run_payload, _quiet_consoles_for_json, _write_json_event, _write_json_stdout
from ..runs import context
from ..runs.clients import discover_scripts, resolve_run
from ..runs.scripts import InstallError, ScriptChoiceError, SharedVenv, choose_script, client_env, missing_module, package_name

console = Console()


def _setup_terminal_venv(venv: SharedVenv, requirements: Path) -> None:
    """The interactive `run`'s venv and per-run requirements: installers write to the terminal, a failure is a clean error."""
    try:
        if not venv.is_ready:
            console.print("Setting up shared venv...", style="dim")
            venv.create(capture=False)
            console.print("Shared venv ready.", style="dim")
        if requirements.exists():
            venv.install("-r", str(requirements), step="requirements", capture=False)
    except TimeoutError as e:
        raise click.ClickException(str(e)) from None
    except InstallError as e:
        raise click.ClickException(f"could not prepare the Python environment in {venv.dir}: {e}") from None


def _run_non_python_script(script: Path, script_args: tuple[str, ...]) -> None:
    """Run a non-Python generated client with its language's toolchain and exit."""
    import shutil

    from ..runs.clients import build_script_commands
    from ..system.processes import resolve_windows_command

    try:
        steps, tool = build_script_commands(script, script_args)
    except ValueError as e:
        raise click.ClickException(str(e)) from e
    executable = shutil.which(tool)
    if executable is None:
        raise click.ClickException(f"cannot run {script.name}: '{tool}' is missing from PATH — install it and retry")
    if sys.platform == "win32":
        try:
            steps[0] = resolve_windows_command([executable, *steps[0][1:]])
        except ValueError as e:
            raise click.ClickException(str(e)) from e
    returncode = 0
    for cmd in steps:
        returncode = subprocess.run(cmd, cwd=str(script.parent), env=client_env(script)).returncode
        if returncode != 0:
            break
    raise SystemExit(returncode)


def _run_showing_stderr(cmd: list[str], folder: Path, env: dict[str, str]) -> tuple[int, str]:
    """Run a client with its stderr shown as it comes, and return its exit code and what it wrote there."""
    read_end, write_end = os.pipe()
    written: list[str] = []

    def show() -> None:
        decoder = io.IncrementalNewlineDecoder(codecs.getincrementaldecoder("utf-8")("replace"), translate=True)
        with open(read_end, "rb", buffering=0) as pipe:
            while True:
                chunk = pipe.read(65536)
                text = decoder.decode(chunk, final=not chunk)
                written.append(text)
                with suppress(OSError, ValueError):  # nobody reads any more; the client goes on
                    sys.stderr.write(text)
                    sys.stderr.flush()
                if not chunk:
                    return

    reader = Thread(target=show, daemon=True)
    reader.start()
    wait: float | None = 1.0  # a stopped client may leave a program that holds the pipe open
    try:
        returncode = subprocess.run(cmd, cwd=str(folder), env=env, stderr=write_end).returncode
        wait = None
    finally:
        os.close(write_end)
        reader.join(wait)
    return returncode, "".join(written)


def _start(cmd: list[str], script: Path, deadline: float | None) -> subprocess.CompletedProcess[bytes]:
    from ..system.processes import run_within

    if deadline is None:
        return subprocess.run(cmd, cwd=str(script.parent), capture_output=True, env=client_env(script))
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(cmd, 0)
    return run_within(cmd, remaining, cwd=str(script.parent), env=client_env(script))


def _run_script_machine_payload(
    *,
    identifier: str,
    script_args: tuple[str, ...],
    file_name: str | None,
    list_scripts: bool,
    auto_install: bool,
    emit_event: CliEventEmitter,
    seconds: float | None = None,
    prefer_recorded: bool = False,
) -> dict:
    """Run or list generated scripts without prompts and with JSON-safe stdout. A client still running after ``seconds`` is stopped."""
    import shutil

    from ..system.processes import decode_process_output

    run_id: str | None = None
    script: Path | None = None
    scripts: list[Path] = []

    try:
        run = resolve_run(identifier, context.session_manager, interactive=False)
        run_id = run["run_id"]
        if not list_scripts and (ctx := click.get_current_context(silent=True)):
            from ..runs.files import working

            ctx.with_resource(working(run_id))
        output_dir = context.config_manager.get("output_dir")
        scripts = discover_scripts(run_id, output_dir, run_metadata=run)
        emit_event("run_resolved", run_id=run_id, script_count=len(scripts))

        if not scripts:
            return _build_run_payload(
                identifier=identifier,
                run_id=run_id,
                scripts=scripts,
                error=f"No runnable scripts found for run {run_id}",
                error_kind_hint="engine_failure",
            )

        if list_scripts:
            return _build_run_payload(
                identifier=identifier,
                run_id=run_id,
                scripts=scripts,
                returncode=0,
            )

        if prefer_recorded and file_name is None and (recorded := run.get("paths", {}).get("script_path")):
            file_name = Path(recorded).name
        try:
            chosen = choose_script(scripts, file_name, run_id)
        except ScriptChoiceError as e:
            return _build_run_payload(identifier=identifier, run_id=run_id, scripts=scripts, error=str(e), error_kind_hint="misuse")
        assert chosen is not None  # choose_script only returns None when it may ask
        script = chosen

        emit_event("script_selected", run_id=run_id, script_path=str(script))

        if script.suffix != ".py":
            from ..runs.clients import build_script_commands

            try:
                steps, tool = build_script_commands(script, script_args)
            except ValueError as e:
                return _build_run_payload(
                    identifier=identifier,
                    run_id=run_id,
                    script_path=str(script),
                    script_args=script_args,
                    scripts=scripts,
                    error=str(e),
                    error_kind_hint="misuse",
                )
            executable = shutil.which(tool)
            if executable is None:
                return _build_run_payload(
                    identifier=identifier,
                    run_id=run_id,
                    script_path=str(script),
                    script_args=script_args,
                    scripts=scripts,
                    error=f"cannot run {script.name}: '{tool}' is missing from PATH — install it and retry",
                    error_kind_hint="config_invalid",
                )
            if sys.platform == "win32":
                from ..system.processes import resolve_windows_command

                try:
                    steps[0] = resolve_windows_command([executable, *steps[0][1:]])
                except ValueError as e:
                    return _build_run_payload(
                        identifier=identifier,
                        run_id=run_id,
                        script_path=str(script),
                        script_args=script_args,
                        scripts=scripts,
                        error=str(e),
                        error_kind_hint="config_invalid",
                    )
            deadline = time.monotonic() + seconds if seconds is not None else None
            binary_result = None
            for cmd in steps:
                emit_event("process_started", run_id=run_id, script_path=str(script))
                binary_result = _start(cmd, script, deadline)
                if binary_result.returncode != 0:
                    break
            assert binary_result is not None, "build_script_commands returned no execution steps"
            return _build_run_payload(
                identifier=identifier,
                run_id=run_id,
                script_path=str(script),
                script_args=script_args,
                returncode=binary_result.returncode,
                stdout=decode_process_output(binary_result.stdout),
                stderr=decode_process_output(binary_result.stderr),
                scripts=scripts,
            )

        venv = SharedVenv.under(output_dir)
        if not venv.is_ready:
            emit_event("venv_setup_started", run_id=run_id, path=str(venv.dir))
            venv.create()
            emit_event("venv_setup_completed", run_id=run_id, path=str(venv.dir))

        requirements = script.parent / "requirements.txt"
        if requirements.exists():
            emit_event("requirements_install_started", run_id=run_id, path=str(requirements))
            venv.install("-r", str(requirements), step="requirements")
            emit_event("requirements_install_completed", run_id=run_id, path=str(requirements))

        deadline = time.monotonic() + seconds if seconds is not None else None
        cmd = [str(venv.python), str(script), *script_args]
        emit_event("process_started", run_id=run_id, script_path=str(script))
        def run_client() -> subprocess.CompletedProcess[str]:
            captured = _start(cmd, script, deadline)
            return subprocess.CompletedProcess(
                captured.args, captured.returncode,
                decode_process_output(captured.stdout, utf8_stream=True),
                decode_process_output(captured.stderr, utf8_stream=True),
            )

        result = run_client()

        stderr = result.stderr or ""
        if result.returncode != 0 and "ModuleNotFoundError: No module named" in stderr:
            missing = missing_module(stderr)
            if missing:
                package = package_name(missing)
                emit_event("dependency_missing", run_id=run_id, package=package)
                if auto_install:
                    emit_event("dependency_install_started", run_id=run_id, package=package)
                    venv.install(package, step="dependency")
                    emit_event("dependency_install_completed", run_id=run_id, package=package)
                    emit_event("process_retried", run_id=run_id, script_path=str(script))
                    result = run_client()
                else:
                    return _build_run_payload(
                        identifier=identifier,
                        run_id=run_id,
                        script_path=str(script),
                        script_args=script_args,
                        returncode=result.returncode,
                        stdout=result.stdout or "",
                        stderr=stderr,
                        scripts=scripts,
                        error=f"missing dependency: {package}",
                        error_kind_hint="engine_failure",
                    )
            elif auto_install:
                # Keep the refusal observable instead of falling through to a
                # generic script-exit error
                return _build_run_payload(
                    identifier=identifier,
                    run_id=run_id,
                    script_path=str(script),
                    script_args=script_args,
                    returncode=result.returncode,
                    stdout=result.stdout or "",
                    stderr=stderr,
                    scripts=scripts,
                    error="refusing to auto-install: no safe package name could be extracted from the ModuleNotFoundError output",
                    error_kind_hint="engine_failure",
                )

        return _build_run_payload(
            identifier=identifier,
            run_id=run_id,
            script_path=str(script),
            script_args=script_args,
            returncode=result.returncode,
            stdout=result.stdout or "",
            stderr=result.stderr or "",
            scripts=scripts,
        )
    except subprocess.TimeoutExpired as e:
        ended = _build_run_payload(
            identifier=identifier,
            run_id=run_id,
            script_path=str(script),
            script_args=script_args,
            returncode=124,
            stdout=decode_process_output(e.output),
            stderr=decode_process_output(e.stderr),
            scripts=scripts,
            error=f"the client was still running after {seconds or e.timeout:g} s",
        )
        return {**ended, "timed_out": True}
    except click.ClickException as e:
        return _build_run_payload(
            identifier=identifier,
            run_id=run_id,
            script_path=str(script) if script else None,
            script_args=script_args,
            scripts=scripts,
            error=e.message,
            error_kind_hint="misuse",
        )
    except InstallError as e:
        return _build_run_payload(
            identifier=identifier,
            run_id=run_id,
            script_path=str(script) if script else None,
            script_args=script_args,
            scripts=scripts,
            error=e,
            error_kind=e.error_kind,
        )
    except KeyboardInterrupt as e:
        return _build_run_payload(
            identifier=identifier,
            run_id=run_id,
            script_path=str(script) if script else None,
            script_args=script_args,
            scripts=scripts,
            error=e,
        )
    except Exception as e:
        return _build_run_payload(
            identifier=identifier,
            run_id=run_id,
            script_path=str(script) if script else None,
            script_args=script_args,
            scripts=scripts,
            error=e,
            error_kind_hint="engine_failure",
        )


def run(
    ctx: click.Context,
    identifier: str,
    script_args: tuple[str, ...],
    file_name: str | None,
    list_scripts: bool,
    no_interactive: bool,
    auto_install: bool,
    as_json: bool,
    json_stream: bool,
) -> None:
    """`rae run`: picks a run's script, prepares its environment and runs it, for the terminal or as JSON."""

    from rich.table import Table
    from rich.text import Text

    machine_output = as_json or json_stream
    no_interactive = no_interactive or machine_output

    if machine_output:
        with _quiet_consoles_for_json() as real_stdout:

            def emit_event(event: str, **fields: Any) -> None:
                if json_stream:
                    _write_json_event(real_stdout, {"event": event, **fields})

            payload = _run_script_machine_payload(
                identifier=identifier,
                script_args=script_args,
                file_name=file_name,
                list_scripts=list_scripts,
                auto_install=auto_install,
                emit_event=emit_event,
            )
            _write_json_stdout(real_stdout, payload, json_stream=json_stream)

        if payload["returncode"] not in (None, 0):
            raise SystemExit(payload["returncode"])
        raise SystemExit(0 if payload["status"] == "ok" else 1)

    # Resolve which run
    run = resolve_run(identifier, context.session_manager, interactive=not no_interactive)
    run_id = run["run_id"]
    if not list_scripts:
        from ..runs.files import working

        ctx.with_resource(working(run_id))
    output_dir = context.config_manager.get("output_dir")

    # Discover scripts (prefer stored path from run metadata, fall back to output_dir)
    scripts = discover_scripts(run_id, output_dir, run_metadata=run)

    prompt_preview = (run.get("prompt") or "")[:80]
    ts = (run.get("timestamp") or "")[:19]
    console.print(Text(f"{run_id}  {ts}  {prompt_preview}", style="dim"))
    if scripts:
        console.print(Text(str(scripts[0].parent), style="dim"))

    if not scripts:
        console.print(f"[red]No runnable scripts found for run {run_id}[/red]")
        raise SystemExit(1)

    # --ls: just list and exit
    if list_scripts:
        table = Table(title=f"Scripts in run {run_id}")
        table.add_column("File", style="cyan")
        table.add_column("Size", justify="right")
        table.add_column("Modified")
        for s in scripts:
            try:
                stat = s.stat()
            except FileNotFoundError:
                table.add_row(Text(s.name), "?", "?")
                continue
            size = f"{stat.st_size:,} B"
            from datetime import datetime

            modified = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M")
            table.add_row(Text(s.name), size, modified)
        console.print(table)
        return

    # Select script
    try:
        chosen = choose_script(scripts, file_name, run_id, can_ask=not (no_interactive or auto_install))
    except ScriptChoiceError as e:
        raise click.ClickException(str(e)) from None
    if chosen is not None:
        script = chosen
    else:
        import questionary

        choices = [questionary.Choice(title=s.name, value=s) for s in scripts]
        script = questionary.select(
            "Select script to run:",
            choices=choices,
        ).ask()
        if script is None:
            raise click.Abort()

    # Non-Python clients: dispatch on extension, no venv involved
    if script.suffix != ".py":
        _run_non_python_script(script, script_args)

    # Shared venv at ~/.reverse-api/runs/.venv (with requests pre-installed)
    venv = SharedVenv.under(output_dir)
    _setup_terminal_venv(venv, script.parent / "requirements.txt")

    python_path = str(venv.python)

    # Execute with real-time output, keep stderr for import error detection
    cmd = [python_path, str(script), *script_args]
    launch_env = client_env()
    returncode, stderr = _run_showing_stderr(cmd, script.parent, launch_env)

    if returncode != 0:
        if "ModuleNotFoundError: No module named" in stderr:
            missing = missing_module(stderr)
            if missing:
                package = package_name(missing)
                console.print(f"[yellow]Missing dependency: {package}[/yellow]")

                if auto_install:
                    install = True
                elif no_interactive:
                    install = False
                else:
                    import questionary

                    install = questionary.confirm(
                        f"Install '{package}' and retry?", default=True
                    ).ask()
                if install:
                    try:
                        venv.install(package, step="dependency", capture=False)
                    except TimeoutError as e:
                        raise click.ClickException(str(e)) from None
                    except InstallError as e:
                        if e.error_kind != "engine_failure":  # the installer could not start
                            raise click.ClickException(f"could not install '{package}': {e}") from None
                        raise click.ClickException(
                            f"could not install '{package}': {e}. Its package may have another name than the module. "
                            f"Install it yourself with: {venv.pip} install <package>"
                        ) from None
                    console.print(f"Installed [green]{package}[/green]. Retrying...")
                    retry_result = subprocess.run(cmd, cwd=str(script.parent), env=launch_env)
                    raise SystemExit(retry_result.returncode)

    raise SystemExit(returncode)
