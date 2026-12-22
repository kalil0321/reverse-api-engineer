"""A shared venv that counts as created, at the paths this platform uses."""

from pathlib import Path

from reverse_api.script_runner import SharedVenv


def ready_venv(venv_dir: Path, *, pip: bool = True) -> SharedVenv:
    venv = SharedVenv(venv_dir)
    venv.python.parent.mkdir(parents=True, exist_ok=True)
    venv.python.write_text("#!/bin/sh\n")
    if pip:
        venv.pip.write_text("#!/bin/sh\n")
    return venv
