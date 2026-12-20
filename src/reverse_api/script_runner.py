"""Running a generated client: choosing its script, and the shared venv Python clients run in."""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

# Seconds to wait for pip or uv, which print nothing while they install.
PIP_INSTALL_TIMEOUT = 300
# How much of an installer's output to include when it fails.
PIP_ERROR_TAIL_CHARS = 1200
# Remembers which requirements files the shared venv already has installed.
REQUIREMENTS_STATE_FILE = ".rae-requirements.json"


class ScriptChoiceError(ValueError):
    """No single script to run without asking: the one named is missing, or several remain."""


def choose_script(scripts: list[Path], file_name: str | None, run_id: str, *, can_ask: bool = False) -> Path | None:
    """The script to run: the one named, else the only one. None when several remain and the caller can ask."""
    available = ", ".join(s.name for s in scripts)
    if file_name:
        matching = [s for s in scripts if s.name == file_name]
        if not matching:
            raise ScriptChoiceError(f"'{file_name}' not found. Available: {available}")
        return matching[0]
    if len(scripts) == 1:
        return scripts[0]
    if can_ask:
        return None
    raise ScriptChoiceError(f"multiple scripts found for run {run_id}; pass --file <name> to choose. Available: {available}")


def _pip_output_tail(stdout: str | None, stderr: str | None) -> str:
    """Last lines of a failed installer's output, where pip prints the actual reason."""
    text = "\n".join(part.strip() for part in (stdout, stderr) if part and part.strip())
    if len(text) <= PIP_ERROR_TAIL_CHARS:
        return text
    return "..." + text[-PIP_ERROR_TAIL_CHARS:]


def pip_install(cmd: list[str], *, step: str, capture: bool = True) -> None:
    """Run an installer command; `step` names it in the error on a timeout or failure.

    Without `capture`, the installer writes to the terminal. With `capture`, a failure
    carries the last lines of its output, so the reason shows up in the error.
    """
    import subprocess

    try:
        subprocess.run(cmd, check=True, capture_output=capture, text=True, errors="replace", timeout=PIP_INSTALL_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"{step}: pip install timed out after {PIP_INSTALL_TIMEOUT} seconds") from None
    except subprocess.CalledProcessError as e:
        message = f"{step}: pip install failed (exit {e.returncode})"
        tail = _pip_output_tail(getattr(e, "stdout", None), getattr(e, "stderr", None))
        if tail:
            message = f"{message}:\n{tail}"
        raise RuntimeError(message) from None


def _find_uv() -> str | None:
    """Return the uv executable when it is installed, so installs can use it instead of pip."""
    import shutil

    return shutil.which("uv")


def _create_venv_command(venv_dir: Path) -> list[str]:
    """Command that creates the shared venv: uv when available, else the standard library."""
    uv = _find_uv()
    if uv:
        return [uv, "venv", "--python", sys.executable, str(venv_dir)]
    return [sys.executable, "-m", "venv", str(venv_dir)]


def _install_command(packages: list[str], *, venv_python: Path, venv_pip: Path, quiet: bool) -> list[str]:
    """Command that installs packages into the shared venv: uv when available, else the venv's pip."""
    uv = _find_uv()
    quiet_args = ["-q"] if quiet else []
    if uv:
        return [uv, "pip", "install", "--python", str(venv_python), *quiet_args, *packages]
    return [str(venv_pip), "install", *quiet_args, *packages]


def requirements_digest(requirements: Path) -> str | None:
    """Hash of a requirements file, or None when it does not exist or has no requirements."""
    import hashlib

    try:
        data = requirements.read_bytes()
    except OSError:
        return None
    if not data.strip():
        return None
    return hashlib.sha256(data).hexdigest()


def _read_requirements_state(venv_dir: Path) -> dict[str, str]:
    """Read the venv's record of installed requirements files; an unreadable record counts as empty."""
    import json

    try:
        data = json.loads((venv_dir / REQUIREMENTS_STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: value for key, value in data.items() if isinstance(key, str) and isinstance(value, str)}


@dataclass(frozen=True)
class SharedVenv:
    """The venv Python clients run in, one for every run under the output folder."""

    dir: Path

    @classmethod
    def under(cls, output_dir: str | None) -> SharedVenv:
        from . import utils

        return cls(utils.get_base_output_dir(output_dir) / ".venv")

    @property
    def _bin(self) -> Path:
        return self.dir / ("Scripts" if sys.platform == "win32" else "bin")

    @property
    def python(self) -> Path:
        return self._bin / ("python.exe" if sys.platform == "win32" else "python")

    @property
    def pip(self) -> Path:
        return self._bin / ("pip.exe" if sys.platform == "win32" else "pip")

    def create(self, *, capture: bool = True) -> None:
        """Create the venv, with requests installed."""
        import shutil
        import subprocess

        try:
            try:
                subprocess.run(_create_venv_command(self.dir), check=True, capture_output=capture, text=True, errors="replace")
            except subprocess.CalledProcessError as e:
                message = f"venv: could not create the shared venv (exit {e.returncode})"
                tail = _pip_output_tail(getattr(e, "stdout", None), getattr(e, "stderr", None))
                if tail:
                    message = f"{message}:\n{tail}"
                raise RuntimeError(message) from None
            self.install("requests", step="venv", capture=capture)
        except BaseException:
            # Otherwise the next run would take the incomplete venv for a finished one.
            shutil.rmtree(self.dir, ignore_errors=True)
            raise

    def install(self, *packages: str, step: str, capture: bool = True) -> None:
        """Install packages into the venv: uv when available, else the venv's pip."""
        pip_install(
            _install_command(list(packages), venv_python=self.python, venv_pip=self.pip, quiet=capture),
            step=step,
            capture=capture,
        )

    def has_requirements(self, requirements: Path, digest: str) -> bool:
        """True when the venv already installed this requirements file with this content."""
        return _read_requirements_state(self.dir).get(str(requirements.resolve())) == digest

    def install_requirements(self, requirements: Path, digest: str, *, capture: bool = True) -> None:
        """Install a run's requirements, then record the content that was installed."""
        self.install("-r", str(requirements), step="requirements", capture=capture)
        self._mark_requirements_installed(requirements, digest)

    def _mark_requirements_installed(self, requirements: Path, digest: str) -> None:
        """Remember an installed requirements file, so the next run with the same content skips the install."""
        import json

        state = _read_requirements_state(self.dir)
        state[str(requirements.resolve())] = digest
        state_path = self.dir / REQUIREMENTS_STATE_FILE
        try:
            tmp = state_path.with_name(state_path.name + ".tmp")
            tmp.write_text(json.dumps(state), encoding="utf-8")
            tmp.replace(state_path)
        except OSError:
            pass  # Best effort: forgetting only costs the next run a reinstall.


# Variables a generated client must not see: credentials of other tools. The code was written by a
# model steered by the captured site, which may ask it to read such names.
_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH|COOKIE|SESSION", re.IGNORECASE)
_SECRET_PREFIXES = (
    "AWS_", "AZURE_", "GOOGLE_", "GCP_", "GCLOUD_",
    "ANTHROPIC_", "OPENAI_", "CURSOR_", "GITHUB_", "GH_", "OPENCODE_", "COPILOT_", "CODEX_", "HERMES_",
)


# The user's own opt-in, the only one: the client's .env and .env.example are model-written, so they cannot grant it.
PASS_ENV = "RAE_RUN_PASS_ENV"


def client_env() -> dict[str, str]:
    """The environment a generated client runs in: this one, less other tools' credentials.

    A credential-looking variable reaches the client only when the user names it in ``RAE_RUN_PASS_ENV``
    (comma separated). The client reads its own credentials from the ``.env`` beside it.
    """
    passed = {name.strip() for name in os.environ.get(PASS_ENV, "").split(",") if name.strip()}
    env = {
        name: value
        for name, value in os.environ.items()
        if name in passed or not (_SECRET_NAME.search(name) or name.upper().startswith(_SECRET_PREFIXES))
    }
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def missing_module(stderr: str) -> str | None:
    """Extract a missing top-level module name from a ModuleNotFoundError message.

    Returns None if no module name is found or the name is not a plain Python
    identifier — a genuine ModuleNotFoundError always names one, and rejecting
    anything else prevents a crafted error message from smuggling pip options
    or arbitrary install targets.
    """
    match = re.search(r"No module named ['\"]([^'\"]+)['\"]", stderr)
    if not match:
        return None
    missing = match.group(1).split(".")[0]
    # fullmatch, since $ in re.match would accept a trailing newline
    if not re.fullmatch(r"[a-zA-Z0-9_]+", missing) or len(missing) > 64:
        return None
    return missing
