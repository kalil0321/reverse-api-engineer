"""Running a generated client: choosing its script, and the shared venv Python clients run in."""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

# Seconds to wait for pip, which prints nothing while it installs.
PIP_INSTALL_TIMEOUT = 300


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


def pip_install(cmd: list[str], *, step: str, capture: bool = True) -> None:
    """Run a `pip install` command; `step` names it in the error on a timeout. Without `capture`, pip writes to the terminal."""
    import subprocess

    try:
        subprocess.run(cmd, check=True, capture_output=capture, text=True, errors="replace", timeout=PIP_INSTALL_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"{step}: pip install timed out after {PIP_INSTALL_TIMEOUT} seconds") from None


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
            subprocess.run([sys.executable, "-m", "venv", str(self.dir)], check=True, capture_output=capture, text=True, errors="replace")
            self.install("requests", step="venv", capture=capture)
        except BaseException:
            # Otherwise the next run would take the incomplete venv for a finished one.
            shutil.rmtree(self.dir, ignore_errors=True)
            raise

    def install(self, *packages: str, step: str, capture: bool = True) -> None:
        pip_install([str(self.pip), "install", "-q", *packages], step=step, capture=capture)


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
