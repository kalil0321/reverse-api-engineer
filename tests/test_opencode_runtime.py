"""Tests for managed OpenCode server startup."""

from __future__ import annotations

import io
import signal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2 as httpx
import pytest

from reverse_api import opencode_runtime
from tests.fake_secrets import fake_secret

SECRET, OTHER, MINE, PRINTED = fake_secret(), fake_secret(), fake_secret("m"), fake_secret("p")


@pytest.fixture(autouse=True)
def reset_runtime_state():
    opencode_runtime._PROCESS = None
    opencode_runtime._PROCESS_URL = None
    opencode_runtime._PROCESS_ENV_OVERRIDES = {}
    opencode_runtime._MANAGED_PASSWORD = None
    # Unit tests use fake Popen objects; never run native taskkill on their PIDs.
    with patch.object(opencode_runtime.subprocess, "run", return_value=MagicMock(returncode=1)):
        yield
    opencode_runtime._PROCESS = None
    opencode_runtime._PROCESS_URL = None
    opencode_runtime._PROCESS_ENV_OVERRIDES = {}
    opencode_runtime._MANAGED_PASSWORD = None


def opencode(routes: dict[str, Any], base_url: str = "http://127.0.0.1:4096") -> httpx.AsyncClient:
    """A client whose server answers each path from ``routes``: a response, an exception, or a callable giving one."""

    async def handler(request: httpx.Request) -> httpx.Response:
        answer = routes.get(request.url.path, httpx.Response(404))
        if callable(answer) and not isinstance(answer, httpx.Response):
            answer = answer(request)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return httpx.AsyncClient(base_url=base_url, transport=httpx.MockTransport(handler))


def info(version: str = "2.6.6") -> httpx.Response:
    return httpx.Response(200, json={"version": version})


def data(value: Any) -> httpx.Response:
    return httpx.Response(200, json={"location": {"directory": "/w"}, "data": value})


MODELS = [
    {"id": "gpt-paid", "providerID": "openai", "status": "active", "cost": [{"input": 1, "output": 2}], "capabilities": {"tools": True}},
    {"id": "big-pickle", "providerID": "opencode", "status": "active", "cost": [{"input": 0, "output": 0}], "capabilities": {"tools": True}},
    {"id": "no-tools-free", "providerID": "opencode", "status": "active", "cost": [{"input": 0, "output": 0}], "capabilities": {"tools": False}},
    {
        "id": "switched-off",
        "providerID": "opencode",
        "status": "active",
        "enabled": False,
        "cost": [{"input": 0, "output": 0}],
        "capabilities": {"tools": True},
    },
]


def catalog_routes(models: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "/api/info": info(),
        "/api/model": data(MODELS if models is None else models),
        "/api/provider": data([{"id": "openai", "name": "OpenAI"}, {"id": "opencode", "name": "OpenCode"}]),
        "/api/model/default": data(MODELS[0]),
    }


async def test_reuses_healthy_server():
    async with opencode({"/api/info": info()}) as client:
        status = await opencode_runtime.ensure_opencode_server(client, base_url="http://127.0.0.1:4096")

    assert status.started is False
    assert status.health["version"] == "2.6.6"
    assert status.version_warning is None


@pytest.mark.parametrize(
    "version,warning",
    [
        ("2.6.9", None),
        ("2.8.0", None),
        ("2.6.5", "older than v2.6.6"),
        ("2.5.1", "older than v2.6.6"),
        ("3.0.0", "newer than v2.6.6"),
        ("dev", "did not report its version"),
    ],
)
async def test_a_version_rae_was_not_tested_with_gets_a_word(version, warning):
    async with opencode({"/api/info": info(version)}) as client:
        status = await opencode_runtime.ensure_opencode_server(client, base_url="http://127.0.0.1:4096")

    assert (status.version_warning is None) if warning is None else (warning in status.version_warning)


async def test_a_server_still_starting_is_waited_for(monkeypatch: pytest.MonkeyPatch):
    answers = [httpx.Response(503), httpx.Response(503), info()]
    monkeypatch.setattr(opencode_runtime.asyncio, "sleep", AsyncMock())
    async with opencode({"/api/info": lambda request: answers.pop(0)}) as client:
        status = await opencode_runtime.ensure_opencode_server(client, base_url="http://127.0.0.1:4096")

    assert status.health["version"] == "2.6.6" and answers == []


async def test_the_server_rae_starts_is_waited_for_while_it_answers_503(monkeypatch: pytest.MonkeyPatch):
    answers: list[Any] = ["refused", httpx.Response(503), info()]

    def answer(request: httpx.Request) -> Any:
        item = answers.pop(0)
        return httpx.ConnectError("refused", request=request) if item == "refused" else item

    process = server_process()
    monkeypatch.setattr(opencode_runtime.asyncio, "sleep", AsyncMock())
    with patch.object(opencode_runtime, "_config_manager_snapshot", return_value={}):
        with patch.object(opencode_runtime.shutil, "which", side_effect=lambda name: f"/bin/{name}"):
            with patch.object(opencode_runtime.subprocess, "Popen", return_value=process):
                async with opencode({"/api/info": answer}) as client:
                    status = await opencode_runtime.ensure_opencode_server(client, base_url="http://127.0.0.1:4096", timeout=5)

    assert status.started is True and answers == []
    process.terminate.assert_not_called()


async def test_an_opencode_1_server_is_refused_with_what_to_do():
    routes = {"/api/info": httpx.Response(404), "/global/health": httpx.Response(200, json={"healthy": True, "version": "1.19.6"})}
    async with opencode(routes) as client:
        with pytest.raises(opencode_runtime.OpenCodeSetupError) as refused:
            await opencode_runtime.ensure_opencode_server(client, base_url="http://127.0.0.1:4096")

    assert str(refused.value) == (
        "OpenCode v1.19.6 answers at http://127.0.0.1:4096, but rae needs OpenCode 2 (tested with v2.6.6). "
        "Stop that server so rae can start its own, or update it: npm i -g @opencode/cli."
    )


async def test_a_server_that_is_not_opencode_says_what_it_answered():
    # OpenCode 2's web app, or any other site, answers unknown paths with a page.
    page = httpx.Response(200, html="<!doctype html><title>app</title>")
    async with opencode({"/api/info": page, "/global/health": page}, "https://opencode.example.com") as client:
        with pytest.raises(opencode_runtime.OpenCodeSetupError, match=r"/api/info did not answer as an OpenCode 2 server \(HTTP 200\)"):
            await opencode_runtime.ensure_opencode_server(client, base_url="https://opencode.example.com")


@pytest.mark.parametrize(
    "base_url,advice",
    [("http://127.0.0.1:4096", ", or stop that server so rae can start its own."), ("https://opencode.example.com", " (user opencode).")],
)
async def test_a_server_with_another_password_says_where_to_find_it(base_url, advice):
    async with opencode({"/api/info": httpx.Response(401, json={"_tag": "UnauthorizedError"})}, base_url) as client:
        with pytest.raises(opencode_runtime.OpenCodeAuthError) as refused:
            await opencode_runtime.ensure_opencode_server(client, base_url=base_url)

    assert "set OPENCODE_PASSWORD to the one `opencode serve` printed" in str(refused.value)
    assert advice in str(refused.value)
    # OpenCode 1 asks for a password the same way.
    assert str(refused.value).endswith("If that server is OpenCode 1, update it: rae needs OpenCode 2 (npm i -g @opencode/cli).")


async def test_a_refused_password_names_the_opencode_1_username_rae_no_longer_sends(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENCODE_SERVER_USERNAME", "admin")
    async with opencode({"/api/info": httpx.Response(401, json={"_tag": "UnauthorizedError"})}, "https://opencode.example.com") as client:
        with pytest.raises(opencode_runtime.OpenCodeAuthError, match="OPENCODE_SERVER_USERNAME is not used: OpenCode 2 has the one user opencode"):
            await opencode_runtime.ensure_opencode_server(client, base_url="https://opencode.example.com")


async def test_credentials_in_the_server_address_are_never_shown():
    base_url = f"https://opencode:{SECRET}@server.example"
    async with opencode({"/api/info": httpx.Response(401, json={"_tag": "UnauthorizedError"})}, base_url) as client:
        with pytest.raises(opencode_runtime.OpenCodeAuthError) as refused:
            await opencode_runtime.ensure_opencode_server(client, base_url=base_url)

    assert SECRET not in str(refused.value) and "OpenCode at https://server.example wants a password" in str(refused.value)


@pytest.mark.parametrize(
    "url,shown",
    [
        (f"https://opencode:{SECRET}@server.example:8443/oc?token={OTHER}#x", "https://server.example:8443/oc"),
        ("http://[::1]:4096", "http://[::1]:4096"),
        ("http://127.0.0.1:4096", "http://127.0.0.1:4096"),
    ],
)
def test_an_address_is_shown_without_what_may_be_a_secret(url, shown):
    assert opencode_runtime.display_url(url) == shown


async def test_reading_the_catalog_reuses_the_server_a_run_set_up(monkeypatch: pytest.MonkeyPatch):
    running = MagicMock()
    running.poll.return_value = None
    opencode_runtime._PROCESS = running
    opencode_runtime._PROCESS_URL = "http://127.0.0.1:4096"
    opencode_runtime._PROCESS_ENV_OVERRIDES = {"OPENCODE_CONFIG_CONTENT": '{"ollama":true}'}

    async with opencode({"/api/info": info()}) as client:
        status = await opencode_runtime.ensure_opencode_server(client, base_url="http://127.0.0.1:4096")

    assert status.started is False
    running.terminate.assert_not_called()
    assert opencode_runtime._PROCESS is running


async def test_a_server_needing_other_settings_is_not_restarted_once_auto_start_is_off(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("RAE_OPENCODE_AUTO_START", "0")
    running = MagicMock()
    running.poll.return_value = None
    opencode_runtime._PROCESS = running
    opencode_runtime._PROCESS_URL = "http://127.0.0.1:4096"
    opencode_runtime._PROCESS_ENV_OVERRIDES = {"OPENCODE_CONFIG_CONTENT": '{"ollama":true}'}

    async with opencode({"/api/info": info()}) as client:
        with pytest.raises(opencode_runtime.OpenCodeSetupError, match="automatic startup is disabled"):
            await opencode_runtime.ensure_opencode_server(client, base_url="http://127.0.0.1:4096", env_overrides={})

    running.terminate.assert_not_called()


@pytest.mark.parametrize("package", ["opencode-ai", "opencode-ai@1.18.31", " opencode-ai@latest "])
def test_an_opencode_1_package_from_the_environment_is_refused_at_once(monkeypatch: pytest.MonkeyPatch, package):
    monkeypatch.setenv("RAE_OPENCODE_PACKAGE", package)
    with pytest.raises(opencode_runtime.OpenCodeSetupError) as refused:
        opencode_runtime.opencode_npx_package()
    assert str(refused.value) == (
        f"RAE_OPENCODE_PACKAGE names {package.strip()}, OpenCode 1, but rae needs OpenCode 2: "
        "unset it to use @opencode/cli@2.6.6, or set it to an @opencode/cli release."
    )


async def test_the_catalog_groups_the_usable_models_by_provider():
    async with opencode(catalog_routes()) as client:
        catalog = await opencode_runtime.get_opencode_model_catalog(client, {"location[directory]": "/w"})

    assert catalog["default"] == {"openai": "gpt-paid"}
    assert [(p["id"], p["name"], sorted(p["models"])) for p in catalog["providers"]] == [
        ("openai", "OpenAI", ["gpt-paid"]),
        ("opencode", "OpenCode", ["big-pickle", "no-tools-free", "switched-off"]),
    ]


async def test_a_default_model_without_an_id_is_ignored():
    routes = {**catalog_routes(), "/api/model/default": data({"providerID": "openai"})}
    async with opencode(routes) as client:
        catalog = await opencode_runtime.get_opencode_model_catalog(client)

    assert catalog["default"] == {}
    assert [p["id"] for p in catalog["providers"]] == ["openai", "opencode"]


async def test_a_server_that_just_started_is_given_a_moment_to_list_its_models(monkeypatch: pytest.MonkeyPatch):
    answers = [data([]), data([]), data(MODELS)]
    monkeypatch.setattr(opencode_runtime.asyncio, "sleep", AsyncMock())
    routes = {**catalog_routes(), "/api/model": lambda request: answers.pop(0)}
    async with opencode(routes) as client:
        catalog = await opencode_runtime.get_opencode_model_catalog(client)

    assert [p["id"] for p in catalog["providers"]] == ["openai", "opencode"]


def test_free_and_selectable_models_read_opencode_2_fields():
    big_pickle, no_tools, switched_off = MODELS[1], MODELS[2], MODELS[3]
    assert opencode_runtime.opencode_model_is_free("opencode", "big-pickle", big_pickle)
    assert not opencode_runtime.opencode_model_is_free("openai", "gpt-paid", MODELS[0])
    assert opencode_runtime.opencode_model_is_free("opencode", "x", {"cost": [{"input": 0, "output": 0}, {"input": 0, "output": 0}]})
    assert not opencode_runtime.opencode_model_is_free("opencode", "x", {"cost": [{"input": 0, "output": 0}, {"input": 1, "output": 1}]})
    assert opencode_runtime.opencode_model_is_selectable(big_pickle)
    assert not opencode_runtime.opencode_model_is_selectable(no_tools)
    assert not opencode_runtime.opencode_model_is_selectable(switched_off)


async def test_validates_connected_provider_model_pair():
    async with opencode(catalog_routes()) as client:
        assert await opencode_runtime.validate_opencode_model(client, "opencode", "big-pickle") == ("opencode", "big-pickle")


GATEWAY_MODELS = [
    *MODELS,
    {"id": "qwen38-flash", "providerID": "llama-server-local", "status": "active", "cost": [], "capabilities": {"tools": True}},
    {"id": "anthropic/claude-sonnet-5.5", "providerID": "openrouter", "status": "active", "cost": [{"input": 3, "output": 15}]},
]


@pytest.mark.parametrize(
    "provider,model,used",
    [
        ("opencode", "llama-server-local/qwen38-flash", ("llama-server-local", "qwen38-flash")),
        ("openrouter", "anthropic/claude-sonnet-5.5", ("openrouter", "anthropic/claude-sonnet-5.5")),
        ("opencode", "openrouter/anthropic/claude-sonnet-5.5", ("openrouter", "anthropic/claude-sonnet-5.5")),
    ],
)
async def test_a_model_written_as_provider_slash_model_runs_on_that_provider(provider, model, used):
    async with opencode(catalog_routes(GATEWAY_MODELS)) as client:
        assert await opencode_runtime.validate_opencode_model(client, provider, model) == used


async def test_a_provider_set_on_purpose_is_kept_when_its_model_id_starts_with_another_provider():
    # OpenRouter's `openai/...` IDs must not quietly run on the user's own OpenAI account.
    async with opencode(catalog_routes()) as client:
        with pytest.raises(opencode_runtime.OpenCodeSetupError, match="provider 'openrouter' is not connected"):
            await opencode_runtime.validate_opencode_model(client, "openrouter", "openai/gpt-paid")


async def test_a_mistyped_reference_suggests_the_models_of_the_provider_it_names():
    async with opencode(catalog_routes(GATEWAY_MODELS)) as client:
        with pytest.raises(opencode_runtime.OpenCodeSetupError) as refused:
            await opencode_runtime.validate_opencode_model(client, "opencode", "llama-server-local/qwen38-flsh")

    assert str(refused.value).startswith(
        "Invalid OpenCode model pairing: llama-server-local/qwen38-flsh is not available. Try: llama-server-local/qwen38-flash."
    )


@pytest.mark.parametrize(
    "configured,used",
    [
        (("opencode", "ollama/qwen3:4b"), ("ollama", "ollama/qwen3:4b")),
        (("ollama", "qwen3:4b"), ("ollama", "qwen3:4b")),
        (("openrouter", "ollama/qwen3:4b"), ("openrouter", "ollama/qwen3:4b")),
    ],
)
def test_an_ollama_reference_under_the_default_provider_is_an_ollama_model(configured, used):
    assert opencode_runtime.opencode_model_reference(*configured) == used


@pytest.mark.parametrize(
    "provider,model,expected",
    [
        ("ollama", "ollama/qwen3:4b", ("ollama", "ollama/qwen3:4b")),
        ("opencode", "ollama/qwen3:4b", ("ollama", "ollama/qwen3:4b")),
        ("ollama", "qwen3:4b", ("ollama", "qwen3:4b")),
        ("openrouter", "ollama/qwen3:4b", ("openrouter", "ollama/qwen3:4b")),
    ],
)
def test_an_ollama_model_written_with_its_provider_names_the_installed_model(provider, model, expected):
    assert opencode_runtime.opencode_model_reference(provider, model) == expected


async def test_a_catalog_the_server_cannot_give_says_which_route_failed():
    routes = {**catalog_routes(), "/api/model": httpx.Response(500)}
    async with opencode(routes) as client:
        with pytest.raises(opencode_runtime.OpenCodeSetupError, match=r"could not list its models \(HTTP 500 from /api/model\)"):
            await opencode_runtime.validate_opencode_model(client, "opencode", "big-pickle")


async def test_invalid_provider_suggests_connected_and_free_models():
    async with opencode(catalog_routes()) as client:
        with pytest.raises(opencode_runtime.OpenCodeSetupError) as refused:
            await opencode_runtime.validate_opencode_model(client, "anthropic", "claude-opus-4-6")

    message = str(refused.value)
    assert "provider 'anthropic' is not connected" in message
    assert "Connected providers: openai, opencode." in message
    assert "Free options currently available: opencode/big-pickle." in message


async def test_invalid_model_suggests_valid_pair_for_provider():
    async with opencode(catalog_routes()) as client:
        with pytest.raises(opencode_runtime.OpenCodeSetupError) as refused:
            await opencode_runtime.validate_opencode_model(client, "opencode", "gone")

    # The free model is already among the suggestions: it is not listed twice.
    assert str(refused.value) == (
        "Invalid OpenCode model pairing: opencode/gone is not available. Try: opencode/big-pickle. Change OpenCode Model in /settings."
    )


async def test_rejects_model_without_tool_calling():
    async with opencode(catalog_routes()) as client:
        with pytest.raises(opencode_runtime.OpenCodeSetupError, match="does not support tool calling"):
            await opencode_runtime.validate_opencode_model(client, "opencode", "no-tools-free")


def started_after_refusals(refusals: int = 1) -> Any:
    calls = {"n": 0}

    def answer(request: httpx.Request) -> Any:
        calls["n"] += 1
        return httpx.ConnectError("refused", request=request) if calls["n"] <= refusals else info()

    return answer


def server_process(password: str = PRINTED) -> MagicMock:
    """The npx launcher of a server that prints its own password, as OpenCode 2 does without one."""
    process = MagicMock()
    process.poll.return_value = None
    process.stdout = io.BytesIO(f"server listening on http://127.0.0.1:4096\nserver password {password}\n".encode())
    return process


@pytest.mark.parametrize("env", [{}, {"OPENCODE_PASSWORD": MINE}, {"OPENCODE_SERVER_PASSWORD": OTHER}])
async def test_the_server_rae_starts_makes_its_own_password_which_no_tool_can_read(monkeypatch: pytest.MonkeyPatch, env):
    for name in ("OPENCODE_PASSWORD", "OPENCODE_SERVER_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    seen: list[str] = []
    calls = {"n": 0}

    def answer(request: httpx.Request) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.ConnectError("refused", request=request)
        seen.append(request.headers.get("authorization", ""))
        return info()

    process = server_process()
    monkeypatch.setattr(opencode_runtime.asyncio, "sleep", AsyncMock())
    with patch.object(opencode_runtime, "_config_manager_snapshot", return_value={}):
        # On Windows the launcher is looked up again by its full path.
        with patch.object(opencode_runtime.shutil, "which", side_effect=lambda name: name if name.startswith("/bin/") else f"/bin/{name}"):
            with patch.object(opencode_runtime.subprocess, "Popen", return_value=process) as popen:
                async with opencode({"/api/info": answer}) as client:
                    status = await opencode_runtime.ensure_opencode_server(
                        client, base_url="http://127.0.0.1:4096", env_overrides={"OPENCODE_CONFIG_CONTENT": "{}"}, timeout=5
                    )

    assert status.started is True and status.package == "@opencode/cli@2.6.6"
    assert popen.call_args.args[0] == ["/bin/npx", "-y", "@opencode/cli@2.6.6", "serve", "--hostname", "127.0.0.1", "--port", "4096"]
    child_env = popen.call_args.kwargs["env"]
    assert "OPENCODE_PASSWORD" not in child_env and "OPENCODE_SERVER_PASSWORD" not in child_env
    assert child_env["OPENCODE_CONFIG_CONTENT"] == "{}"
    assert seen[-1] == httpx.BasicAuth("opencode", PRINTED)._auth_header
    assert opencode_runtime.opencode_password("http://127.0.0.1:4096") == PRINTED
    # A server elsewhere still gets the user's own password.
    assert opencode_runtime.opencode_password("https://opencode.example.com") == next(iter(env.values()), "")


def test_the_printed_password_goes_with_its_server(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENCODE_PASSWORD", MINE)
    process = server_process()
    opencode_runtime._PROCESS, opencode_runtime._PROCESS_URL = process, "http://127.0.0.1:4096"
    opencode_runtime._MANAGED_PASSWORD = PRINTED
    assert opencode_runtime.opencode_password("http://127.0.0.1:4096") == PRINTED

    process.poll.return_value = 0  # it exited; another server may answer there now
    assert opencode_runtime.opencode_password("http://127.0.0.1:4096") == MINE


def test_a_password_is_sent_as_it_was_given(monkeypatch: pytest.MonkeyPatch):
    padded = f" {SECRET} {OTHER} "  # spaces around and inside
    monkeypatch.setenv("OPENCODE_PASSWORD", padded)
    assert opencode_runtime.opencode_password("https://opencode.example.com") == padded


def test_the_location_is_rae_s_directory_only_on_this_machine(monkeypatch: pytest.MonkeyPatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert opencode_runtime.opencode_location("http://127.0.0.1:4096") == {"location[directory]": str(tmp_path.resolve())}
    assert opencode_runtime.opencode_location("https://opencode.example.com") == {}


async def test_disabled_auto_start_has_actionable_error(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("RAE_OPENCODE_AUTO_START", "0")
    async with opencode({"/api/info": started_after_refusals(99)}) as client:
        with pytest.raises(opencode_runtime.OpenCodeSetupError, match="disabled"):
            await opencode_runtime.ensure_opencode_server(client, base_url="http://127.0.0.1:4096")


async def test_restarts_managed_server_when_provider_config_changes():
    old_process = MagicMock()
    old_process.poll.return_value = None
    new_process = server_process()
    opencode_runtime._PROCESS = old_process
    opencode_runtime._PROCESS_URL = "http://127.0.0.1:4096"
    opencode_runtime._PROCESS_ENV_OVERRIDES = {"OPENCODE_CONFIG_CONTENT": '{"old":true}'}

    with patch.object(opencode_runtime, "_config_manager_snapshot", return_value={}):
        with patch.object(opencode_runtime.shutil, "which", side_effect=lambda name: f"/bin/{name}"):
            with patch.object(opencode_runtime.subprocess, "Popen", return_value=new_process):
                async with opencode({"/api/info": info()}) as client:
                    status = await opencode_runtime.ensure_opencode_server(
                        client,
                        base_url="http://127.0.0.1:4096",
                        env_overrides={"OPENCODE_CONFIG_CONTENT": '{"ollama":true}'},
                        timeout=1,
                    )

    assert status.started is True
    old_process.terminate.assert_called_once_with()
    assert opencode_runtime._PROCESS_ENV_OVERRIDES == {"OPENCODE_CONFIG_CONTENT": '{"ollama":true}'}


async def test_refuses_to_auto_start_remote_host():
    request = httpx.Request("GET", "https://opencode.example.com/api/info")
    client = AsyncMock()
    client.get = AsyncMock(side_effect=httpx.ConnectError("refused", request=request))

    with patch.object(opencode_runtime, "_config_manager_snapshot", return_value={}):
        with pytest.raises(opencode_runtime.OpenCodeSetupError, match=r"ConnectError: refused.*only starts OpenCode on this machine"):
            await opencode_runtime.ensure_opencode_server(client, base_url="http://opencode.example.com:4096")
    assert client.get.await_args.kwargs["timeout"] == 10.0  # a remote server gets the network's time to answer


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
    monkeypatch.setenv("RAE_OPENCODE_PACKAGE", "@opencode/cli@test")
    monkeypatch.setenv("RAE_OPENCODE_AUTO_START", "false")

    assert opencode_runtime.opencode_base_url() == "http://localhost:7777"
    assert opencode_runtime.opencode_npx_package() == "@opencode/cli@test"
    assert opencode_runtime.opencode_auto_start() is False


def test_silence_limit_reads_the_environment_and_config(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("RAE_OPENCODE_SILENCE_LIMIT", raising=False)
    assert opencode_runtime.opencode_silence_limit(600.0) == 600.0
    with patch.object(opencode_runtime, "_config_manager_snapshot", return_value={"opencode_silence_limit": 45}):
        assert opencode_runtime.opencode_silence_limit(600.0) == 45.0
    with patch.object(opencode_runtime, "_config_manager_snapshot", return_value={"opencode_silence_limit": 0}):
        assert opencode_runtime.opencode_silence_limit(600.0) == 600.0
    monkeypatch.setenv("RAE_OPENCODE_SILENCE_LIMIT", "12.5")
    assert opencode_runtime.opencode_silence_limit(600.0) == 12.5
    monkeypatch.setenv("RAE_OPENCODE_SILENCE_LIMIT", "not-a-number")
    with patch.object(opencode_runtime, "_config_manager_snapshot", return_value={"opencode_silence_limit": 45}):
        assert opencode_runtime.opencode_silence_limit(600.0) == 45.0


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


def test_a_server_on_this_machine_is_reached_without_the_environments_proxy(monkeypatch: pytest.MonkeyPatch):
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:9")

    local = opencode_runtime.opencode_client("http://127.0.0.1:4096")
    remote = opencode_runtime.opencode_client("https://opencode.example.com")

    assert local._transport_for_url(httpx.URL("http://127.0.0.1:4096/api/info")) is local._transport
    assert remote._transport_for_url(httpx.URL("https://opencode.example.com/api/info")) is not remote._transport


def ollama_catalog(*names: str) -> dict:
    model = {"status": "active", "capabilities": {"tools": True}}
    return {"providers": [{"id": "ollama", "models": {name: dict(model) for name in names}}], "default": {}}


@pytest.mark.parametrize(
    "offered,chosen",
    [(("ollama/abc:latest", "abc:latest"), "ollama/abc:latest"), (("abc:latest",), "abc:latest")],
)
def test_an_ollama_model_s_full_name_is_tried_before_the_name_without_its_prefix(offered, chosen):
    assert opencode_runtime._resolve(ollama_catalog(*offered), "ollama", "ollama/abc:latest") == ("ollama", chosen)


def test_a_shorthand_after_a_provider_names_the_model_it_stands_for():
    payload = {"providers": [{"id": "anthropic", "models": {"claude-opus-4-6": {}}}], "default": {}}
    assert opencode_runtime._resolve(payload, "opencode", "anthropic/opus", {"opus": "claude-opus-4-6"}) == ("anthropic", "claude-opus-4-6")


@pytest.mark.parametrize("package", ["legacy@npm:opencode-ai@1.18.31", "npm:opencode-ai@1.18.31"])
def test_an_npm_alias_of_opencode_1_is_refused_too(monkeypatch: pytest.MonkeyPatch, package):
    monkeypatch.setenv("RAE_OPENCODE_PACKAGE", package)
    with pytest.raises(opencode_runtime.OpenCodeSetupError, match="names .*, OpenCode 1, but rae needs OpenCode 2"):
        opencode_runtime.opencode_npx_package()


def test_a_saved_package_that_is_an_alias_of_opencode_1_is_refused(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("RAE_OPENCODE_PACKAGE", raising=False)
    with patch.object(opencode_runtime, "_config_manager_snapshot", return_value={"opencode_npx_package": "old@npm:opencode-ai@1.19.6"}):
        with pytest.raises(opencode_runtime.OpenCodeSetupError, match="^opencode_npx_package names old@npm:opencode-ai@1.19.6, OpenCode 1"):
            opencode_runtime.opencode_npx_package()


def test_a_client_that_sends_a_password_over_plain_http_says_so_before_its_first_request(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(opencode_runtime, "_WARNED_PLAIN", set())
    monkeypatch.setenv("OPENCODE_PASSWORD", SECRET)
    shown: list[str] = []

    opencode_runtime.opencode_client("http://gpu-box:4096", warn=shown.append)
    opencode_runtime.opencode_client("http://gpu-box:4096", warn=shown.append)
    with pytest.warns(UserWarning, match="over plain http"):
        opencode_runtime.opencode_client("http://other-box:4096")

    assert shown == [
        "the OpenCode password goes to http://gpu-box:4096 over plain http, readable on the way: use https to reach a server on another machine."
    ]


def test_a_url_in_any_text_is_shown_without_its_credentials_or_query():
    text = f"Client error '403 Forbidden' for url 'https://person:{SECRET}@server.example/api/session?location%5Bdirectory%5D=%2Fw'"
    assert opencode_runtime.redact_urls(text) == "Client error '403 Forbidden' for url 'https://server.example/api/session'"


@pytest.mark.parametrize(
    "text,shown",
    [
        (f"for url 'https://opencode:{SECRET}'{OTHER}@server.example/api/info'", "for url 'https://server.example/api/info'"),
        ("bad gateway from https://upstream.example", "bad gateway from https://upstream.example"),
        (f"see http://[::1]:4096/x?token={OTHER} and https://u:{SECRET}@h/?a=1#f, then", "see http://[::1]:4096/x and https://h/ then"),
    ],
)
def test_redacting_never_fails_and_never_leaves_a_credential(text, shown):
    assert opencode_runtime.redact_urls(text) == shown



@pytest.mark.parametrize(
    "text,shown",
    [
        (f"GET https://host.example/api?filter[id]=3&token={SECRET} failed", "GET https://host.example/api failed"),
        (f"for url 'https://u:{SECRET}@host.example/a?x=1#frag'", "for url 'https://host.example/a'"),
        ("plain words, no address", "plain words, no address"),
        (f"https://u:{SECRET}@[bad/path?token={OTHER}", "https://[bad"),
    ],
)
def test_every_url_in_a_text_loses_its_credentials_query_and_fragment(text, shown):
    assert opencode_runtime.redact_urls(text) == shown


def test_a_server_address_with_a_space_in_its_password_is_shown_without_it():
    address = f"https://opencode:{SECRET} {OTHER}@server.example:8443/oc"
    assert opencode_runtime.display_url(address) == "https://server.example:8443/oc"


def test_redacting_a_very_long_url_takes_linear_time():
    import time

    path = "a1" * 32_000
    started = time.perf_counter()
    shown = opencode_runtime.redact_urls(f"see https://u:{SECRET}@host.example/{path}?token={SECRET} and {'a.' * 32_000}")
    assert time.perf_counter() - started < 0.05
    assert SECRET not in shown



@pytest.mark.parametrize(
    "text",
    [
        f"https://a.test/api,https://u:{SECRET}@b.test/api",
        f"_https://u:{SECRET}@host.test/api_",
        f"\x1b[31mhttps://u:{SECRET}@host.test/api\x1b[0m",
        f"see https://a.test/x?next=https://u:{SECRET}@b.test/y",
    ],
)
def test_each_url_is_redacted_on_its_own_wherever_it_starts(text):
    assert SECRET not in opencode_runtime.redact_urls(text)


def test_the_secrets_rae_knows_are_redacted_wherever_they_appear(monkeypatch: pytest.MonkeyPatch):
    known = {"env": fake_secret("e"), "old": fake_secret("o"), "address": fake_secret("a"), "printed": fake_secret("p")}
    monkeypatch.setenv("OPENCODE_PASSWORD", known["env"])
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", known["old"])
    monkeypatch.setenv("OPENCODE_BASE_URL", f"https://opencode:{known['address']}@server.example")
    opencode_runtime._MANAGED_PASSWORD = known["printed"]
    opencode_runtime.opencode_base_url()  # the address rae uses, credentials and all

    shown = opencode_runtime.redact_urls(" ".join([*known.values(), f"opencode:{known['address']}"]))

    assert not any(value in shown for value in known.values())


def test_retry_after_parses_seconds_http_dates_and_caps_long_waits():
    from datetime import UTC, datetime, timedelta
    from email.utils import format_datetime

    assert opencode_runtime.retry_after_delay(httpx.Response(429, headers={"Retry-After": "2.5"}), max_delay=10.0) == 2.5
    assert opencode_runtime.retry_after_delay(httpx.Response(429, headers={"Retry-After": "-1"}), max_delay=10.0) == 0.0
    assert opencode_runtime.retry_after_delay(httpx.Response(429, headers={"Retry-After": "999"}), max_delay=10.0) == 10.0
    assert opencode_runtime.retry_after_delay(httpx.Response(429, headers={"Retry-After": "nan"}), max_delay=10.0) is None
    assert opencode_runtime.retry_after_delay(httpx.Response(429, headers={"Retry-After": "inf"}), max_delay=10.0) is None
    assert opencode_runtime.retry_after_delay(httpx.Response(429, headers={"Retry-After": "not-a-date"}), max_delay=10.0) is None
    assert opencode_runtime.retry_after_delay(httpx.Response(429), max_delay=10.0) is None

    future = format_datetime(datetime.now(UTC) + timedelta(seconds=5), usegmt=True)
    parsed = opencode_runtime.retry_after_delay(httpx.Response(429, headers={"Retry-After": future}), max_delay=10.0)
    assert parsed is not None and 0.0 < parsed <= 5.5

    far_future = format_datetime(datetime.now(UTC) + timedelta(seconds=120), usegmt=True)
    assert opencode_runtime.retry_after_delay(httpx.Response(429, headers={"Retry-After": far_future}), max_delay=10.0) == 10.0


async def test_server_info_and_catalog_recover_from_429_with_retry_after(monkeypatch: pytest.MonkeyPatch):
    sleeps: list[float] = []

    async def record_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(opencode_runtime.asyncio, "sleep", record_sleep)
    monkeypatch.setattr(opencode_runtime, "HTTP_RETRY_MAX_DELAY", 30.0)

    info_answers = [httpx.Response(429, headers={"Retry-After": "1.5"}), info()]
    model_answers = [httpx.Response(429, headers={"Retry-After": "2.0"}), data(MODELS)]
    routes = {
        **catalog_routes(),
        "/api/info": lambda request: info_answers.pop(0),
        "/api/model": lambda request: model_answers.pop(0),
    }
    async with opencode(routes) as client:
        status = await opencode_runtime.ensure_opencode_server(client, base_url="http://127.0.0.1:4096")
        catalog = await opencode_runtime.get_opencode_model_catalog(client)

    assert status.health["version"] == "2.6.6"
    assert [p["id"] for p in catalog["providers"]] == ["openai", "opencode"]
    assert sleeps == [1.5, 2.0]


async def test_exhausted_catalog_retries_report_attempt_count_and_elapsed_time(monkeypatch: pytest.MonkeyPatch):
    sleeps: list[float] = []

    async def record_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(opencode_runtime.asyncio, "sleep", record_sleep)
    routes = {**catalog_routes(), "/api/model": httpx.Response(429)}
    async with opencode(routes) as client:
        with pytest.raises(
            opencode_runtime.OpenCodeSetupError,
            match=r"could not list its models \(HTTP 429 from /api/model\) after 3 attempts \(\d+\.\d+s\)\.",
        ):
            await opencode_runtime.get_opencode_model_catalog(client)

    assert len(sleeps) == 2
