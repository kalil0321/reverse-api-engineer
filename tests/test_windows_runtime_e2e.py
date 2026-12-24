"""Opt-in Windows acceptance with installed Chrome and the real OpenCode runtime.

Run in the prepared live-windows job; no model or production site is accessed.
"""

import asyncio
import os
import socket
import sys
import time

import pytest

from reverse_api.engines.opencode import client as http_client
from reverse_api.engines.opencode import managed
from reverse_api.engines.opencode import server as opencode_server

pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("RAE_WINDOWS_RUNTIME_E2E") != "1",
    reason="opt-in native Windows runtime acceptance",
)


def test_managed_opencode_releases_listener(tmp_path, monkeypatch):

    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "OPENCODE_CONFIG_DIR"):
        monkeypatch.setenv(key, str(tmp_path / key))
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"share":"disabled"}')
    monkeypatch.delenv("RAE_OPENCODE_PACKAGE", raising=False)  # the pinned OpenCode 2 release
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"

    async def start():
        async with http_client.opencode_client(base_url) as client:
            return await opencode_server.ensure_opencode_server(client, base_url=base_url)

    try:
        status = asyncio.run(start())
        assert status.started
    finally:
        managed.stop_managed_opencode_server()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with socket.socket() as probe:
            probe.settimeout(0.2)
            if probe.connect_ex(("127.0.0.1", port)) != 0:
                return
        time.sleep(0.1)
    pytest.fail("OpenCode still listens after its managed launcher was stopped")
