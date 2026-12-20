"""Tests for managed OpenCode server startup."""

from __future__ import annotations

import signal
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2 as httpx
import pytest

from reverse_api import opencode_runtime


@pytest.fixture(autouse=True)
def reset_runtime_state():
    opencode_runtime._PROCESS = None
    opencode_runtime._PROCESS_URL = None
    opencode_runtime._PROCESS_ENV_OVERRIDES = {}
    # Unit tests use fake Popen objects; never run native taskkill on their PIDs.
    with patch.object(opencode_runtime.subprocess, "run", return_value=MagicMock(returncode=1)):
        yield
    opencode_runtime._PROCESS = None
    opencode_runtime._PROCESS_URL = None
    opencode_runtime._PROCESS_ENV_OVERRIDES = {}


def _health_response(version: str = "1.18.4") -> MagicMock:
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json.return_value = {"healthy": True, "version": version}
    return response


def _catalog_response() -> MagicMock:
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json.return_value = {
        "default": {"openai": "gpt-paid", "opencode": "big-pickle"},
        "providers": [
            {
                "id": "openai",
                "models": {
                    "gpt-paid": {
                        "status": "active",
                        "cost": {"input": 1, "output": 2},
                        "capabilities": {"toolcall": True},
                    }
                },
            },
            {
                "id": "opencode",
                "models": {
                    "big-pickle": {
                        "status": "active",
                        "cost": {"input": 0, "output": 0},
                        "capabilities": {"toolcall": True},
                    },
                    "no-tools-free": {
                        "status": "active",
                        "cost": {"input": 0, "output": 0},
                        "capabilities": {"toolcall": False},
                    },
                },
            },
        ],
    }
    return response


@pytest.mark.asyncio
async def test_reuses_healthy_server():
    client = AsyncMock()
    client.get = AsyncMock(return_value=_health_response())

    status = await opencode_runtime.ensure_opencode_server(client, base_url="http://127.0.0.1:4096")

    assert status.health["version"] == "1.18.4"
    assert status.started is False
    assert status.version_warning is None


@pytest.mark.asyncio
async def test_warns_for_compatible_but_older_server():
    client = AsyncMock()
    client.get = AsyncMock(return_value=_health_response("1.0.203"))

    status = await opencode_runtime.ensure_opencode_server(client, base_url="http://127.0.0.1:4096")

    assert "older than RAE's tested v1.18.4" in str(status.version_warning)


@pytest.mark.asyncio
async def test_validates_connected_provider_model_pair():
    client = AsyncMock()
    client.get = AsyncMock(return_value=_catalog_response())

    await opencode_runtime.validate_opencode_model(client, "opencode", "big-pickle")

    client.get.assert_awaited_once_with("/config/providers", timeout=10.0)


@pytest.mark.asyncio
async def test_model_catalog_endpoint_is_required_for_compatibility():
    request = httpx.Request("GET", "http://127.0.0.1:4096/config/providers")
    response = httpx.Response(404, request=request)
    client = AsyncMock()
    client.get = AsyncMock(return_value=response)

    with pytest.raises(opencode_runtime.OpenCodeSetupError, match="server is incompatible"):
        await opencode_runtime.validate_opencode_model(client, "opencode", "big-pickle")


@pytest.mark.asyncio
async def test_invalid_provider_suggests_connected_and_free_models():
    client = AsyncMock()
    client.get = AsyncMock(return_value=_catalog_response())

    with pytest.raises(opencode_runtime.OpenCodeSetupError) as error:
        await opencode_runtime.validate_opencode_model(client, "anthropic", "claude-opus-4-6")

    message = str(error.value)
    assert "provider 'anthropic' is not connected" in message
    assert "Connected providers: openai, opencode" in message
    assert "opencode/big-pickle" in message
    assert "/settings" in message


@pytest.mark.asyncio
async def test_invalid_model_suggests_valid_pair_for_provider():
    client = AsyncMock()
    client.get = AsyncMock(return_value=_catalog_response())

    with pytest.raises(opencode_runtime.OpenCodeSetupError) as error:
        await opencode_runtime.validate_opencode_model(client, "openai", "missing")

    message = str(error.value)
    assert "openai/missing is not available" in message
    assert "Try: openai/gpt-paid" in message
    assert "opencode/big-pickle" in message


@pytest.mark.asyncio
async def test_rejects_model_without_tool_calling():
    client = AsyncMock()
    client.get = AsyncMock(return_value=_catalog_response())

    with pytest.raises(opencode_runtime.OpenCodeSetupError, match="does not support tool calling"):
        await opencode_runtime.validate_opencode_model(client, "opencode", "no-tools-free")


@pytest.mark.asyncio
async def test_starts_latest_package_without_global_opencode(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "secret")
    request = httpx.Request("GET", "http://127.0.0.1:4096/global/health")
    client = AsyncMock()
    client.get = AsyncMock(side_effect=[httpx.ConnectError("refused", request=request), _health_response()])
    process = MagicMock()
    process.poll.return_value = None

    with patch.object(opencode_runtime, "_config_manager_snapshot", return_value={}):
        with patch.object(
            opencode_runtime.shutil,
            "which",
            side_effect=lambda name: None if name == "opencode" else name if name.startswith("/bin/") else f"/bin/{name}",
        ):
            with patch.object(opencode_runtime.subprocess, "Popen", return_value=process) as popen:
                status = await opencode_runtime.ensure_opencode_server(
                    client,
                    base_url="http://127.0.0.1:4096",
                    env_overrides={"OPENCODE_CONFIG_CONTENT": "{}"},
                    timeout=1,
                )

    assert status.started is True
    assert status.package == "opencode-ai@1.19.6"
    assert client.get.await_args_list[0].kwargs == {"timeout": 2.0}
    argv = popen.call_args.args[0]
    assert argv == [
        "/bin/npx",
        "-y",
        "opencode-ai@1.19.6",
        "serve",
        "--hostname",
        "127.0.0.1",
        "--port",
        "4096",
    ]
    assert popen.call_args.kwargs["env"]["OPENCODE_SERVER_PASSWORD"] == "secret"
    assert popen.call_args.kwargs["env"]["OPENCODE_CONFIG_CONTENT"] == "{}"


@pytest.mark.asyncio
async def test_disabled_auto_start_has_actionable_error(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("RAE_OPENCODE_AUTO_START", "0")
    request = httpx.Request("GET", "http://127.0.0.1:4096/global/health")
    client = AsyncMock()
    client.get = AsyncMock(side_effect=httpx.ConnectError("refused", request=request))

    with pytest.raises(opencode_runtime.OpenCodeSetupError, match="disabled"):
        await opencode_runtime.ensure_opencode_server(client, base_url="http://127.0.0.1:4096")


@pytest.mark.asyncio
async def test_restarts_managed_server_when_provider_config_changes():
    client = AsyncMock()
    client.get = AsyncMock(side_effect=[_health_response(), _health_response()])
    old_process = MagicMock()
    old_process.poll.return_value = None
    new_process = MagicMock()
    new_process.poll.return_value = None
    opencode_runtime._PROCESS = old_process
    opencode_runtime._PROCESS_URL = "http://127.0.0.1:4096"
    opencode_runtime._PROCESS_ENV_OVERRIDES = {"OPENCODE_CONFIG_CONTENT": '{"old":true}'}

    with patch.object(opencode_runtime, "_config_manager_snapshot", return_value={}):
        with patch.object(opencode_runtime.shutil, "which", side_effect=lambda name: f"/bin/{name}"):
            with patch.object(opencode_runtime.subprocess, "Popen", return_value=new_process):
                status = await opencode_runtime.ensure_opencode_server(
                    client,
                    base_url="http://127.0.0.1:4096",
                    env_overrides={"OPENCODE_CONFIG_CONTENT": '{"ollama":true}'},
                    timeout=1,
                )

    assert status.started is True
    old_process.terminate.assert_called_once_with()
    assert opencode_runtime._PROCESS_ENV_OVERRIDES == {"OPENCODE_CONFIG_CONTENT": '{"ollama":true}'}


@pytest.mark.asyncio
async def test_refuses_to_auto_start_remote_host():
    request = httpx.Request("GET", "https://opencode.example.com/global/health")
    client = AsyncMock()
    client.get = AsyncMock(side_effect=httpx.ConnectError("refused", request=request))

    with patch.object(opencode_runtime, "_config_manager_snapshot", return_value={}):
        with pytest.raises(opencode_runtime.OpenCodeSetupError, match=r"ConnectError: refused.*only starts OpenCode on this machine"):
            await opencode_runtime.ensure_opencode_server(client, base_url="http://opencode.example.com:4096")
    assert client.get.await_args.kwargs["timeout"] == 10.0  # a remote server gets the network's time to answer


def health_answer(status: int, body: object) -> MagicMock:
    request = httpx.Request("GET", "https://opencode.example.com/global/health")
    response = MagicMock(status_code=status)
    response.json.side_effect = body if isinstance(body, Exception) else None
    response.json.return_value = None if isinstance(body, Exception) else body
    if status >= 400:
        response.raise_for_status.side_effect = httpx.HTTPStatusError("error", request=request, response=MagicMock(status_code=status))
    return response


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,body,message",
    [
        (200, ValueError("Expecting value"), r"did not answer as an OpenCode server \(HTTP 200, not a JSON object\)"),
        (200, ["not", "an", "object"], r"did not answer as an OpenCode server"),
        (404, {}, r"answered /global/health with HTTP 404"),
        (502, {}, r"answered /global/health with HTTP 502"),
    ],
)
async def test_a_server_that_is_not_opencode_says_what_it_answered(status, body, message):
    client = AsyncMock()
    client.get = AsyncMock(return_value=health_answer(status, body))
    with pytest.raises(opencode_runtime.OpenCodeSetupError, match=message):
        await opencode_runtime.ensure_opencode_server(client, base_url="https://opencode.example.com")


@pytest.mark.asyncio
async def test_a_password_protected_server_still_asks_for_its_password():
    client = AsyncMock()
    client.get = AsyncMock(return_value=health_answer(401, {}))
    with pytest.raises(httpx.HTTPStatusError):
        await opencode_runtime.ensure_opencode_server(client, base_url="https://opencode.example.com")


@pytest.mark.asyncio
async def test_start_timeout_stops_managed_child():
    request = httpx.Request("GET", "http://127.0.0.1:4096/global/health")
    client = AsyncMock()
    client.get = AsyncMock(side_effect=httpx.ConnectError("refused", request=request))
    process = MagicMock()
    process.poll.return_value = None

    with patch.object(opencode_runtime, "_config_manager_snapshot", return_value={}):
        with patch.object(opencode_runtime.shutil, "which", side_effect=lambda name: f"/bin/{name}"):
            with patch.object(opencode_runtime.subprocess, "Popen", return_value=process):
                with patch.object(opencode_runtime.time, "monotonic", side_effect=[0.0, 2.0]):
                    with pytest.raises(opencode_runtime.OpenCodeSetupError, match="Timed out"):
                        await opencode_runtime.ensure_opencode_server(
                            client,
                            base_url="http://127.0.0.1:4096",
                            timeout=1,
                        )

    process.terminate.assert_called_once_with()


def test_runtime_settings_environment_overrides(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENCODE_BASE_URL", "http://localhost:7777/")
    monkeypatch.setenv("RAE_OPENCODE_PACKAGE", "opencode-ai@test")
    monkeypatch.setenv("RAE_OPENCODE_AUTO_START", "false")

    assert opencode_runtime.opencode_base_url() == "http://localhost:7777"
    assert opencode_runtime.opencode_npx_package() == "opencode-ai@test"
    assert opencode_runtime.opencode_auto_start() is False


def test_stop_managed_server_terminates_child():
    process = MagicMock()
    process.poll.return_value = None
    opencode_runtime._PROCESS = process
    opencode_runtime._PROCESS_URL = "http://127.0.0.1:4096"

    opencode_runtime.stop_managed_opencode_server()

    process.terminate.assert_called_once_with()
    process.wait.assert_called_once_with(timeout=3)
    assert opencode_runtime._PROCESS is None


def test_windows_shutdown_terminates_entire_tree():
    process = MagicMock(pid=12345)
    process.poll.return_value = None
    opencode_runtime._PROCESS = process
    with patch.object(opencode_runtime.sys, "platform", "win32"):
        with patch.object(opencode_runtime.subprocess, "run", return_value=MagicMock(returncode=0)) as run:
            opencode_runtime.stop_managed_opencode_server()
    assert run.call_args.args[0][1:] == ["/PID", "12345", "/T", "/F"]
    assert run.call_args.args[0][0].endswith("taskkill.exe")
    process.terminate.assert_not_called()
    process.wait.assert_called_once_with(timeout=3)
    assert opencode_runtime._PROCESS is None


def test_windows_shutdown_falls_back_when_taskkill_unavailable():
    process = MagicMock(pid=12345)
    process.poll.return_value = None
    opencode_runtime._PROCESS = process
    with patch.object(opencode_runtime.sys, "platform", "win32"):
        with patch.object(opencode_runtime.subprocess, "run", side_effect=OSError("missing taskkill")):
            opencode_runtime.stop_managed_opencode_server()
    process.terminate.assert_called_once_with()
    process.wait.assert_called_once_with(timeout=3)


def test_stopping_the_server_stops_its_whole_process_group():
    process = MagicMock(pid=4242)
    process.poll.return_value = None
    opencode_runtime._PROCESS = process
    with patch.object(opencode_runtime.sys, "platform", "darwin"), patch.object(opencode_runtime.os, "killpg", create=True) as killpg:
        killpg.side_effect = [None, ProcessLookupError()]  # SIGTERM, then the group is found empty
        opencode_runtime.stop_managed_opencode_server()
    process.terminate.assert_called_once_with()
    assert [c.args for c in killpg.call_args_list] == [(4242, opencode_runtime.signal.SIGTERM), (4242, 0)]


def test_a_server_whose_launcher_exited_is_still_stopped():
    process = MagicMock(pid=4242)
    process.poll.return_value = 0  # npx is gone, opencode may not be
    opencode_runtime._PROCESS = process
    with patch.object(opencode_runtime.sys, "platform", "linux"), patch.object(opencode_runtime.os, "killpg", create=True) as killpg:
        killpg.side_effect = [None, None, ProcessLookupError()]
        opencode_runtime.stop_managed_opencode_server()
    process.terminate.assert_not_called()
    assert [c.args for c in killpg.call_args_list] == [(4242, opencode_runtime.signal.SIGTERM), (4242, 0), (4242, 0)]


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="process groups are POSIX")
def test_a_group_left_after_the_grace_period_is_killed():
    with patch.object(opencode_runtime.os, "killpg", create=True) as killpg:
        opencode_runtime._stop_group(4242, grace=0)
    assert [c.args for c in killpg.call_args_list] == [(4242, opencode_runtime.signal.SIGTERM), (4242, opencode_runtime.signal.SIGKILL)]


def test_only_a_real_process_id_is_signalled():
    with patch.object(opencode_runtime.os, "killpg", create=True) as killpg:
        opencode_runtime._stop_group(MagicMock())
        opencode_runtime._stop_group(1)
    killpg.assert_not_called()
