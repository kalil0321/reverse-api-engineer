"""A shared venv that counts as created, at the paths this platform uses, and a client that fails in it."""

import os
import subprocess
from pathlib import Path
from typing import Any

from reverse_api.runs.scripts import SharedVenv


def failed_client(stderr: str, options: dict[str, Any]) -> subprocess.CompletedProcess[bytes]:
    """What subprocess.run gives, with these ``options``, for a client that wrote this in the terminal and failed."""
    os.write(options["stderr"], stderr.encode())
    return subprocess.CompletedProcess([], 1)


def ready_venv(venv_dir: Path, *, pip: bool = True) -> SharedVenv:
    venv = SharedVenv(venv_dir)
    venv.python.parent.mkdir(parents=True, exist_ok=True)
    venv.python.write_text("#!/bin/sh\n")
    if pip:
        venv.pip.write_text("#!/bin/sh\n")
    return venv
