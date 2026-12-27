"""The shield ends with the browser's server, and leaves none of its processes behind."""

import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from reverse_api.privacy.server import Server
from reverse_api.privacy.vault import Vault
from reverse_api.system import processes

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="signals and ps")

SERVER = """
import json, os, signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], start_new_session=True)
print(json.dumps({"id": 1, "result": {"pids": [os.getpid(), child.pid]}}), flush=True)
line = sys.stdin.readline()
print(json.dumps({"id": 2, "result": {}}), flush=True)
if sys.argv[1] == "dies":
    time.sleep(2)
    os.kill(os.getpid(), signal.SIGKILL)
while True: time.sleep(1)
"""


def _alive(pid):
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


@pytest.mark.parametrize("way", ["stdin", "term", "deaf", "dies"])
def test_nothing_is_left_when_one_side_goes_away(way):
    vault = Vault.create()
    options = ["--vault", str(vault.path), "--patience", "2"]
    command = [sys.executable, "-P", "-m", "reverse_api.privacy.shield", *options, "--", sys.executable, "-c", SERVER, way]
    shield = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    pids = json.loads(shield.stdout.readline())["result"]["pids"]
    try:
        assert all(map(_alive, pids))
        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "x", "arguments": {}}}
        if way != "stdin":
            shield.stdin.write(json.dumps(call).encode() + b"\n")
            shield.stdin.flush()
            shield.stdout.readline()
        if way in ("stdin", "deaf"):
            shield.stdin.close()
        elif way == "term":
            shield.send_signal(signal.SIGTERM)
        shield.wait(timeout=60)
        end = time.time() + 5
        while any(map(_alive, pids)) and time.time() < end:
            time.sleep(0.1)
        assert not any(map(_alive, pids))
    finally:
        shield.kill()
        for pid in pids:
            if _alive(pid):
                os.kill(pid, signal.SIGKILL)
        vault.destroy()


def test_the_end_of_the_reader_is_known_whatever_ends_it(monkeypatch):
    def broken(_line):
        raise RecursionError

    server = Server([sys.executable, "-c", "import time; print(1, flush=True); time.sleep(300)"], lambda _: None, broken, patience=0.2)
    try:
        reader = threading.Thread(target=server._read)
        monkeypatch.setattr(threading, "excepthook", lambda _: None)
        reader.start()
        reader.join(timeout=60)
        assert server._over.is_set()
    finally:
        server._process.kill()
        server._process.wait()


def test_a_process_given_the_number_of_one_that_ended_is_left_alone(monkeypatch):
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
    try:
        start = processes.running()[bystander.pid][1]
        assert processes.still_running({bystander.pid: start}) == {bystander.pid: start}
        server = Server([sys.executable, "-c", ""], lambda _: None, lambda _: None, patience=0.2)
        server._family = {bystander.pid: "Thu Jan  1 00:00:00 1970"}
        server._leave()
        assert bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait()


def test_the_servers_temporary_folder_goes_with_a_run_that_is_over(tmp_path):
    vault, folder = Vault.create(), tmp_path / "temporary"
    server = "import os, pathlib, sys, tempfile; pathlib.Path(tempfile.gettempdir(), 'x').write_text('x'); print('{}', flush=True); sys.stdin.read()"
    options = ["--vault", str(vault.path), "--temporary", str(folder)]
    command = [sys.executable, "-P", "-m", "reverse_api.privacy.shield", *options, "--", sys.executable, "-c", server]
    for over in (False, True):
        shield = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        shield.stdout.readline()
        assert (folder / "x").exists()
        if over:
            vault.destroy()
        shield.communicate(timeout=60)
        assert folder.exists() is not over
