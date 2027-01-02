"""Running a generated client: choosing its script, and the shared venv Python clients run in."""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from .. import paths
from .clients import installed_tsx

# Seconds to wait for each step of the venv: creating it, seeding pip, installing. pip and uv print nothing meanwhile.
PIP_INSTALL_TIMEOUT = 300
# How much of an installer's output to include when it fails.
PIP_ERROR_TAIL_CHARS = 1200


class ScriptChoiceError(ValueError):
    """No single script to run without asking: the one named is missing, or several remain."""


class InstallError(RuntimeError):
    """An installer failed or could not start. Its kind for --json is set here: its output, which may say anything,
    never decides it."""

    def __init__(self, message: str, *, error_kind: str = "engine_failure") -> None:
        super().__init__(message)
        self.error_kind = error_kind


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


# A request path as pip prints it without its host, "url: /private/demo.whl?token=...": its query and fragment may
# hold a signed token. It ends where redact_urls ends a URL.
_REQUEST_QUERY = re.compile(r"([^\s?#'\"]*/[^\s?#'\"]*)[?#][^\s'\"]*")


def _output_tail(*outputs: bytes | str | None) -> str:
    """The end of a failed installer's output, where it says why, with no credentials in its URLs and request paths."""
    from ..engines.opencode.redact import redact_urls
    from ..system.processes import decode_process_output

    text = redact_urls("\n".join(part for output in outputs if (part := decode_process_output(output).strip())))
    text = _REQUEST_QUERY.sub(r"\1", text)
    if len(text) <= PIP_ERROR_TAIL_CHARS:
        return text
    return "..." + text[-PIP_ERROR_TAIL_CHARS:]


def run_installer(action: str, cmd: list[str], *, step: str, capture: bool = True) -> None:
    """Run an installer command; `step` and `action`, such as ``uv pip install``, name it in the error on a timeout or failure.

    Without `capture`, the installer writes to the terminal. With `capture`, a failure
    carries the last lines of its output, so the reason shows up in the error.
    """
    import subprocess

    try:
        subprocess.run(cmd, check=True, capture_output=capture, timeout=PIP_INSTALL_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"{step}: {action} timed out after {PIP_INSTALL_TIMEOUT} seconds") from None
    except subprocess.CalledProcessError as e:
        message = f"{step}: {action} failed (exit {e.returncode})"
        if tail := _output_tail(e.stdout, e.stderr):
            message = f"{message}:\n{tail}"
        raise InstallError(message) from None
    except OSError as e:
        kind = "permission_denied" if isinstance(e, PermissionError) else "config_invalid"
        raise InstallError(f"{step}: could not start {action}: {e}", error_kind=kind) from None


def _pip_config_files(venv_dir: Path) -> list[Path]:
    """Where pip looks for configuration files, on every platform and in the venv itself."""
    home = Path(os.path.expanduser("~"))
    files = [
        home / ".config" / "pip" / "pip.conf",
        home / ".pip" / "pip.conf",
        home / "Library" / "Application Support" / "pip" / "pip.conf",
        Path("/etc/pip.conf"),
    ]
    if xdg_home := os.environ.get("XDG_CONFIG_HOME"):
        files.append(Path(xdg_home) / "pip" / "pip.conf")
    files += [Path(d) / "pip" / "pip.conf" for d in os.environ.get("XDG_CONFIG_DIRS", "/etc/xdg").split(os.pathsep) if d]
    files += [Path(os.environ[name]) / "pip" / "pip.ini" for name in ("APPDATA", "PROGRAMDATA") if os.environ.get(name)]
    return [*files, venv_dir / "pip.conf", venv_dir / "pip.ini"]


def _pip_configured(venv_dir: Path) -> bool:
    """Whether pip has settings, a PIP_ variable or a configuration file. uv ignores them all, so pip installs then: the
    user's index, hash policy, constraints and certificates still apply."""
    return any(name.upper().startswith("PIP_") for name in os.environ) or any(os.path.isfile(path) for path in _pip_config_files(venv_dir))


def _find_uv() -> str | None:
    """uv in PATH's absolute directories, never the working directory."""
    from ..system.node import trusted_which

    return trusted_which("uv")


def _uv_command(venv_dir: Path, *args: str) -> list[str] | None:
    """A uv command, or None when pip should install: uv is missing, or pip has settings uv would ignore.

    With ``--no-config``, no uv settings file applies, such as a ``uv.toml`` of the project in the working directory.
    """
    if _pip_configured(venv_dir) or (uv := _find_uv()) is None:
        return None
    from ..system.processes import resolve_windows_command

    try:
        return resolve_windows_command([uv, "--no-config", *args])
    except ValueError:
        return None  # a Windows batch launcher that cannot take these arguments safely


def _create_venv_command(venv_dir: Path) -> tuple[str, list[str]]:
    """The installer that creates the shared venv, and its command. uv seeds pip, which a run without uv installs with."""
    if uv := _uv_command(venv_dir, "venv", "--seed", "--python", sys.executable, str(venv_dir)):
        return "uv venv", uv
    return "python -m venv", [sys.executable, "-m", "venv", str(venv_dir)]


def _install_command(venv: SharedVenv, packages: list[str], *, quiet: bool) -> tuple[str, list[str]]:
    """The installer that installs packages into the shared venv, and its command: uv when it may, else the venv's pip."""
    quiet_args = ["-q"] if quiet else []
    if uv := _uv_command(venv.dir, "pip", "install", "--python", str(venv.python), *quiet_args, *packages):
        return "uv pip install", uv
    return "pip install", [str(venv.pip), "install", *quiet_args, *packages]


@dataclass(frozen=True)
class SharedVenv:
    """The venv Python clients run in, one for every run under the output folder."""

    dir: Path

    @classmethod
    def under(cls, output_dir: str | None) -> SharedVenv:
        return cls(paths.get_base_output_dir(output_dir) / ".venv")

    @property
    def _bin(self) -> Path:
        return self.dir / ("Scripts" if sys.platform == "win32" else "bin")

    @property
    def python(self) -> Path:
        return self._bin / ("python.exe" if sys.platform == "win32" else "python")

    @property
    def pip(self) -> Path:
        return self._bin / ("pip.exe" if sys.platform == "win32" else "pip")

    @property
    def is_ready(self) -> bool:
        """Whether its Python exists: a killed creation can leave the folder behind."""
        return self.python.is_file()

    def create(self, *, capture: bool = True) -> None:
        """Create the venv, with requests installed."""
        import shutil

        if self.dir.exists() and not self.is_ready:
            shutil.rmtree(self.dir, ignore_errors=True)
        try:
            run_installer(*_create_venv_command(self.dir), step="venv", capture=capture)
            self.install("requests", step="venv", capture=capture)
        except BaseException:
            # Otherwise the next run would take the incomplete venv for a finished one.
            shutil.rmtree(self.dir, ignore_errors=True)
            raise

    def install(self, *packages: str, step: str, capture: bool = True) -> None:
        """Install packages into the venv: uv when it may, else the venv's pip."""
        action, cmd = _install_command(self, list(packages), quiet=capture)
        if action == "pip install" and self.python.is_file() and not self.pip.is_file():
            # A venv without pip, as uv makes one without --seed: pip comes from the wheel Python bundles.
            run_installer("python -m ensurepip", [str(self.python), "-m", "ensurepip", "--default-pip"], step=step, capture=capture)
        run_installer(action, cmd, step=step, capture=capture)


# Variables a generated client must not see: credentials of other tools. The code was written by a
# model steered by the captured site, which may ask it to read such names.
_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH|COOKIE|SESSION", re.IGNORECASE)
_SECRET_PREFIXES = (
    "AWS_", "AZURE_", "GOOGLE_", "GCP_", "GCLOUD_",
    "ANTHROPIC_", "OPENAI_", "CURSOR_", "GITHUB_", "GH_", "OPENCODE_", "COPILOT_", "CODEX_", "HERMES_",
)


# The user's own opt-in, the only one: the client's .env and .env.example are model-written, so they cannot grant it.
PASS_ENV = "RAE_RUN_PASS_ENV"


def client_env(script: Path | None = None) -> dict[str, str]:
    """The environment a generated client runs in: this one, less other tools' credentials.

    A credential-looking variable reaches the client only when the user names it in ``RAE_RUN_PASS_ENV``
    (comma separated). The client reads its own credentials from the ``.env`` beside it.
    A TypeScript ``script`` started with its folder's own tsx also gets the ``node_modules/.bin`` folders on PATH.
    """
    passed = {name.strip() for name in os.environ.get(PASS_ENV, "").split(",") if name.strip()}
    if sys.platform == "win32":  # os.environ gives every name in capitals there
        passed = {name.upper() for name in passed}
    env = {
        name: value
        for name, value in os.environ.items()
        if name in passed or not (_SECRET_NAME.search(name) or name.upper().startswith(_SECRET_PREFIXES))
    }
    env["PYTHONIOENCODING"] = "utf-8"
    if script and script.suffix == ".ts" and installed_tsx(folder := script.resolve().parent):
        # As npx does: node_modules/.bin of the folder and of every parent, so programs are found by name.
        bins = [str(directory / "node_modules" / ".bin") for directory in (folder, *folder.parents)]
        env["PATH"] = os.pathsep.join([*bins, env.get("PATH") or os.defpath])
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


# Modules whose PyPI package has another name. Under the module's own name PyPI has nothing, or an unrelated project:
# "jwt" is not PyJWT and "crypto" is not pycryptodome. Installed in the shared venv, that would stay for every client.
_PACKAGE_NAMES = {
    "Crypto": "pycryptodome",
    "Cryptodome": "pycryptodomex",
    "OpenSSL": "pyOpenSSL",
    "PIL": "Pillow",
    "attr": "attrs",
    "bs4": "beautifulsoup4",
    "cv2": "opencv-python",
    "dateutil": "python-dateutil",
    "dns": "dnspython",
    "docx": "python-docx",
    "dotenv": "python-dotenv",
    "engineio": "python-engineio",
    "execjs": "PyExecJS",
    "fitz": "PyMuPDF",
    "grpc": "grpcio",
    "jose": "python-jose",
    "jwt": "PyJWT",
    "magic": "python-magic",
    "nacl": "PyNaCl",
    "serial": "pyserial",
    "skimage": "scikit-image",
    "sklearn": "scikit-learn",
    "slugify": "python-slugify",
    "snappy": "python-snappy",
    "socketio": "python-socketio",
    "socks": "PySocks",
    "websocket": "websocket-client",
    "yaml": "PyYAML",
}


def package_name(module: str) -> str:
    """The PyPI package that provides a top-level module: the module's own name, unless it is known to have another."""
    return _PACKAGE_NAMES.get(module, module)
