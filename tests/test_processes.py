"""Tests for the commands a run waits for before it starts."""

import asyncio
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from reverse_api.system.processes import run_setup


def appears(path: Path, within: float) -> bool:
    deadline = time.monotonic() + within
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    return path.exists()


@pytest.mark.parametrize("stopped", [True, False], ids=["run stopped", "too long"])
def test_a_setup_command_ends_with_everything_it_started(monkeypatch, tmp_path, stopped):
    started, done = tmp_path / "started", tmp_path / "done"
    session = MagicMock(stopping=False)
    monkeypatch.setattr("reverse_api.repl.ledger._bridge", session)
    tool = f"import time; open({str(started)!r}, 'w').close(); time.sleep(3); open({str(done)!r}, 'w').close()"
    launcher = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {tool!r}])"

    def stop_once_started():
        appears(started, 20)
        session.stopping = stopped

    threading.Thread(target=stop_once_started, daemon=True).start()
    with pytest.raises(asyncio.CancelledError if stopped else subprocess.TimeoutExpired):
        run_setup([sys.executable, "-c", launcher], timeout=60 if stopped else 2)
    assert started.exists() and not done.exists()
    assert not appears(done, 3.5), "what the command had started went on"


def test_a_stopped_run_starts_no_setup_command(monkeypatch, tmp_path):
    monkeypatch.setattr("reverse_api.repl.ledger._bridge", MagicMock(stopping=True))
    popen = MagicMock()
    monkeypatch.setattr(subprocess, "Popen", popen)
    with pytest.raises(asyncio.CancelledError):
        run_setup(["npm", "install"], timeout=60)
    popen.assert_not_called()


def test_a_setup_command_gives_what_it_printed(tmp_path):
    code = "import os, sys, time; print('out é', os.getcwd()); time.sleep(0.5); print('err', file=sys.stderr); sys.exit(3)"
    done = run_setup([sys.executable, "-X", "utf8", "-c", code], timeout=30, cwd=str(tmp_path))
    assert (done.returncode, done.stderr.strip()) == (3, "err")
    assert done.stdout.startswith("out é") and tmp_path.name in done.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="process groups are read with os.getpgid")
@pytest.mark.parametrize("in_session", [True, False])
def test_ctrl_c_reaches_a_setup_command_outside_the_session(monkeypatch, in_session):
    monkeypatch.setattr("reverse_api.repl.ledger._bridge", MagicMock(stopping=False) if in_session else None)
    done = run_setup([sys.executable, "-c", "import os; print(os.getpgid(0))"], timeout=30)
    assert (int(done.stdout) != os.getpgid(0)) is in_session


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
@pytest.mark.parametrize("failure", [OSError(), subprocess.TimeoutExpired("ps", 10), 1, 0])
def test_an_unavailable_process_list_leaves_only_the_group_to_stop(monkeypatch, failure):
    from reverse_api.system import processes

    def ps(*args, **kwargs):
        if isinstance(failure, Exception):
            raise failure
        listing = f"{os.getpid()} 1 S now\n" if failure else "1 0 S now\n"
        return subprocess.CompletedProcess(args, failure, listing)

    monkeypatch.setattr(subprocess, "run", ps)
    assert processes.running() is None
    process = MagicMock(pid=42)
    process.poll.return_value = None
    group, single = MagicMock(), MagicMock()
    monkeypatch.setattr(os, "killpg", group)
    monkeypatch.setattr(os, "kill", single)
    processes._kill_tree(process, {43: "then"}, None)
    group.assert_called_once_with(process.pid, signal.SIGKILL)
    process.kill.assert_called_once()
    single.assert_not_called()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows jobs")
def test_what_runs_outside_the_job_of_a_client_is_stopped_too():
    """As with Python from the Microsoft Store, whose processes leave the job."""
    import ctypes

    from reverse_api.system import processes

    kernel = ctypes.WinDLL("kernel32")
    kernel.CreateJobObjectW.restype = ctypes.c_void_p
    job = kernel.CreateJobObjectW(None, None)
    worker = "import time; print('ready', flush=True); time.sleep(30)"
    client = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {worker!r}])"
    with subprocess.Popen([sys.executable, "-c", client], stdout=subprocess.PIPE) as process:
        assert process.stdout.readline().strip() == b"ready"
        processes._kill_tree(process, {}, job)
        process.wait(timeout=10)
    kernel.CloseHandle(ctypes.c_void_p(job))
