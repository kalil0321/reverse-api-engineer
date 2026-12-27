"""Tests for Ollama discovery and OpenCode configuration."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2 as httpx
import pytest

from reverse_api.engines.ollama import opencode as ollama_opencode
from reverse_api.engines.ollama import runtime as ollama_runtime
from tests.fake_secrets import fake_secret

SECRET, OTHER = fake_secret(), fake_secret()


def _tags_payload() -> dict:
    return {
        "models": [
            {
                "name": "qwen3:4b",
                "size": 2_497_000_000,
            },
            {
                "name": "tiny:no-tools",
                "size": 100,
            },
            {
                "name": "tools:short-context",
                "size": 200,
            },
        ]
    }


def _show_payload(model: str) -> dict:
    metadata = {
        "qwen3:4b": ("qwen3", ["completion", "tools", "thinking"], "4.0B", 262_144),
        "tiny:no-tools": ("llama", ["completion"], "1B", 131_072),
        "tools:short-context": ("qwen", ["completion", "tools"], "2B", 32_768),
    }
    architecture, capabilities, parameter_size, context_length = metadata[model]
    return {
        "capabilities": capabilities,
        "details": {"parameter_size": parameter_size},
        "model_info": {
            "general.architecture": architecture,
            f"{architecture}.context_length": context_length,
        },
    }


def _models() -> tuple[ollama_runtime.OllamaModel, ...]:
    return tuple(ollama_runtime._parse_model(tag, _show_payload(tag["name"])) for tag in _tags_payload()["models"])


def _response(payload: dict | None = None) -> MagicMock:
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json.return_value = payload if payload is not None else _tags_payload()
    return response


@pytest.fixture(autouse=True)
def reset_runtime_state():
    ollama_runtime._PROCESS = None
    ollama_runtime._PROCESS_URL = None
    ollama_runtime._PROCESS_CONTEXT_LENGTH = None
    yield
    ollama_runtime._PROCESS = None
    ollama_runtime._PROCESS_URL = None
    ollama_runtime._PROCESS_CONTEXT_LENGTH = None


def test_parse_show_metadata_filters_agent_compatible_models():
    models = _models()
    status = ollama_runtime.OllamaStatus(base_url="http://127.0.0.1:11434", models=models)

    assert [model.name for model in models] == ["qwen3:4b", "tiny:no-tools", "tools:short-context"]
    assert [model.name for model in status.compatible_models] == ["qwen3:4b"]


@pytest.mark.asyncio
async def test_reuses_running_ollama():
    client = AsyncMock()
    client.get = AsyncMock(return_value=_response())
    client.post = AsyncMock(side_effect=lambda _path, json: _response(_show_payload(json["model"])))

    with patch.object(ollama_runtime.httpx, "AsyncClient") as async_client:
        async_client.return_value.__aenter__ = AsyncMock(return_value=client)
        async_client.return_value.__aexit__ = AsyncMock(return_value=False)
        status = await ollama_runtime.ensure_ollama_models()

    assert status.started is False
    assert status.allocated_context_length is None
    assert status.models[0].name == "qwen3:4b"
    assert status.models[0].supports_opencode is True
    assert client.post.await_count == 3
    client.post.assert_any_await("/api/show", json={"model": "qwen3:4b"})


@pytest.mark.asyncio
async def test_starts_installed_ollama_daemon(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("RAE_OLLAMA_BASE_URL", "127.0.0.1:11434")
    request = httpx.Request("GET", "http://127.0.0.1:11434/api/tags")
    client = AsyncMock()
    client.get = AsyncMock(side_effect=[httpx.ConnectError("refused", request=request), _response()])
    client.post = AsyncMock(side_effect=lambda _path, json: _response(_show_payload(json["model"])))
    process = MagicMock()
    process.poll.return_value = None

    with patch.object(ollama_runtime.httpx, "AsyncClient") as async_client:
        async_client.return_value.__aenter__ = AsyncMock(return_value=client)
        async_client.return_value.__aexit__ = AsyncMock(return_value=False)
        with patch.object(ollama_runtime.shutil, "which", return_value="/usr/local/bin/ollama"):
            with patch.object(ollama_runtime.subprocess, "Popen", return_value=process) as popen:
                status = await ollama_runtime.ensure_ollama_models(timeout=1)

    assert status.started is True
    assert popen.call_args.args[0] == ["/usr/local/bin/ollama", "serve"]
    assert popen.call_args.kwargs["env"]["OLLAMA_HOST"] == "127.0.0.1:11434"
    assert popen.call_args.kwargs["env"]["OLLAMA_CONTEXT_LENGTH"] == "65536"
    assert status.allocated_context_length == 65_536


@pytest.mark.parametrize(
    ("base_url", "ollama_host"),
    [
        ("http://[::1]:11434", "[::1]:11434"),
        ("http://127.0.0.1:11434", "127.0.0.1:11434"),
        ("http://localhost:11434", "localhost:11434"),
    ],
)
def test_started_ollama_host_is_bracketed_only_for_ipv6(base_url: str, ollama_host: str):
    with patch.object(ollama_runtime.shutil, "which", return_value="/usr/local/bin/ollama"):
        with patch.object(ollama_runtime.subprocess, "Popen", return_value=MagicMock()) as popen:
            ollama_runtime._start_managed_server(base_url)

    assert popen.call_args.kwargs["env"]["OLLAMA_HOST"] == ollama_host


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        b"null",
        b'{"models": "not-a-list"}',
        b"<html>proxy</html>",
    ],
)
async def test_an_unreadable_tags_answer_is_a_setup_error(body: bytes):
    request = httpx.Request("GET", "http://127.0.0.1:11434/api/tags")
    client = AsyncMock()
    client.get = AsyncMock(return_value=httpx.Response(200, content=body, request=request))
    client.post = AsyncMock()

    with patch.object(ollama_runtime.httpx, "AsyncClient") as async_client:
        async_client.return_value.__aenter__ = AsyncMock(return_value=client)
        async_client.return_value.__aexit__ = AsyncMock(return_value=False)
        with pytest.raises(ollama_runtime.OllamaSetupError, match="answered /api/tags with something rae cannot read"):
            await ollama_runtime.ensure_ollama_models()

    client.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unreadable_tags_answer_stops_the_ollama_rae_started(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("RAE_OLLAMA_BASE_URL", "127.0.0.1:11434")
    request = httpx.Request("GET", "http://127.0.0.1:11434/api/tags")
    client = AsyncMock()
    client.get = AsyncMock(
        side_effect=[httpx.ConnectError("refused", request=request), httpx.Response(200, content=b"null", request=request)]
    )
    client.post = AsyncMock()
    process = MagicMock()
    process.poll.return_value = None

    with patch.object(ollama_runtime.httpx, "AsyncClient") as async_client:
        async_client.return_value.__aenter__ = AsyncMock(return_value=client)
        async_client.return_value.__aexit__ = AsyncMock(return_value=False)
        with patch.object(ollama_runtime.shutil, "which", return_value="/usr/local/bin/ollama"):
            with patch.object(ollama_runtime.subprocess, "Popen", return_value=process):
                with pytest.raises(ollama_runtime.OllamaSetupError, match="answered /api/tags with something rae cannot read"):
                    await ollama_runtime.ensure_ollama_models(timeout=1)

    assert ollama_runtime._PROCESS is None
    process.terminate.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_name", "message"),
    [
        ("missing:model", "not installed"),
        ("tiny:no-tools", "does not advertise tool calling"),
        ("tools:short-context", "requires at least 65,536"),
    ],
)
async def test_prepare_model_rejects_incompatible_models(model_name: str, message: str):
    status = ollama_runtime.OllamaStatus(
        base_url="http://127.0.0.1:11434",
        models=_models(),
    )
    with patch.object(ollama_runtime, "ensure_ollama_models", new=AsyncMock(return_value=status)):
        with pytest.raises(ollama_runtime.OllamaSetupError, match=message):
            await ollama_runtime.prepare_ollama_model(model_name)


def ollama_answers(monkeypatch: pytest.MonkeyPatch, generate: httpx.Response, ps: httpx.Response) -> list[str]:
    """Route the running Ollama's load and /api/ps answers; returns the paths asked."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return {"/api/generate": generate, "/api/ps": ps}[request.url.path]

    real = httpx.AsyncClient

    class Client(real):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(ollama_runtime.httpx, "AsyncClient", Client)
    return asked


def loaded(context: int | None) -> httpx.Response:
    model = {"name": "qwen3:4b", "model": "qwen3:4b", **({"context_length": context} if context is not None else {})}
    return httpx.Response(200, json={"models": [model]})


@pytest.mark.asyncio
async def test_a_running_ollama_with_a_small_context_is_refused_with_what_to_change(monkeypatch: pytest.MonkeyPatch):
    ollama_answers(monkeypatch, httpx.Response(200, json={"done_reason": "load"}), loaded(4096))
    status = ollama_runtime.OllamaStatus(base_url="http://127.0.0.1:11434", models=_models())

    with patch.object(ollama_runtime, "ensure_ollama_models", new=AsyncMock(return_value=status)):
        with pytest.raises(ollama_runtime.OllamaSetupError) as refused:
            await ollama_runtime.prepare_ollama_model("qwen3:4b")

    assert str(refused.value) == (
        "Ollama at http://127.0.0.1:11434 runs 'qwen3:4b' with a 4,096-token context; OpenCode requires at least 65,536. "
        "Set Context length to 64k or more in the Ollama app's settings, or start Ollama with OLLAMA_CONTEXT_LENGTH=65536."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("context", [65_536, None])
async def test_a_running_ollama_with_enough_context_or_none_reported_is_used(monkeypatch: pytest.MonkeyPatch, context: int | None):
    asked = ollama_answers(monkeypatch, httpx.Response(200, json={"done_reason": "load"}), loaded(context))
    status = ollama_runtime.OllamaStatus(base_url="http://127.0.0.1:11434", models=_models())

    with patch.object(ollama_runtime, "ensure_ollama_models", new=AsyncMock(return_value=status)):
        setup = await ollama_runtime.prepare_ollama_model("qwen3:4b")

    assert setup.model.name == "qwen3:4b"
    assert asked == ["/api/generate", "/api/ps"]


@pytest.mark.asyncio
async def test_a_model_ollama_cannot_load_says_why_before_the_run(monkeypatch: pytest.MonkeyPatch):
    refusal = httpx.Response(500, json={"error": "model requires more system memory (9.1 GiB) than is available (4.2 GiB)"})
    ollama_answers(monkeypatch, refusal, loaded(None))
    status = ollama_runtime.OllamaStatus(base_url="http://127.0.0.1:11434", models=_models())

    with patch.object(ollama_runtime, "ensure_ollama_models", new=AsyncMock(return_value=status)):
        with pytest.raises(ollama_runtime.OllamaSetupError, match=r"could not load 'qwen3:4b': model requires more system memory"):
            await ollama_runtime.prepare_ollama_model("qwen3:4b")


@pytest.mark.asyncio
async def test_the_ollama_rae_started_is_checked_too_as_a_modelfile_can_shrink_its_context(monkeypatch: pytest.MonkeyPatch):
    ollama_answers(monkeypatch, httpx.Response(200, json={"done_reason": "load"}), loaded(8192))
    status = ollama_runtime.OllamaStatus(base_url="http://127.0.0.1:11434", models=_models(), started=True, allocated_context_length=65_536)

    with patch.object(ollama_runtime, "ensure_ollama_models", new=AsyncMock(return_value=status)):
        with pytest.raises(ollama_runtime.OllamaSetupError, match="with a 8,192-token context"):
            await ollama_runtime.prepare_ollama_model("qwen3:4b")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ps",
    [
        httpx.Response(200, json={"models": [{"name": "qwen3:4b", "context_length": 0}]}),
        httpx.Response(200, json={"models": [{"name": "qwen3:4b", "context_length": "unknown"}]}),
    ],
)
async def test_a_context_ollama_does_not_really_report_does_not_block_the_run(monkeypatch: pytest.MonkeyPatch, ps: httpx.Response):
    ollama_answers(monkeypatch, httpx.Response(200, json={"done_reason": "load"}), ps)
    status = ollama_runtime.OllamaStatus(base_url="http://127.0.0.1:11434", models=_models())

    with patch.object(ollama_runtime, "ensure_ollama_models", new=AsyncMock(return_value=status)):
        setup = await ollama_runtime.prepare_ollama_model("qwen3:4b")

    assert setup.runtime_context_length is None


def ollama_sequence(monkeypatch: pytest.MonkeyPatch, generate: httpx.Response | Exception, *ps: httpx.Response | Exception) -> list[str]:
    """The load answer, then one /api/ps answer per call, the last one repeated; an exception is raised instead."""
    asked: list[str] = []
    answers = list(ps)

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        answer = generate if request.url.path == "/api/generate" else answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    real = httpx.AsyncClient

    class Client(real):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(ollama_runtime.httpx, "AsyncClient", Client)
    return asked


LOADED = httpx.Response(200, json={"done_reason": "load"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "generate,ps,reason",
    [
        (LOADED, httpx.Response(403, text="forbidden"), r"could not say which context it runs 'qwen3:4b' with \(HTTP 403 from /api/ps\)"),
        (LOADED, httpx.Response(503, text="busy"), r"\(HTTP 503 from /api/ps\)"),
        (LOADED, httpx.Response(200, json=["not", "an", "object"]), r"answered /api/ps with something rae cannot read"),
        (LOADED, httpx.Response(200, text="<html>proxy</html>"), r"answered /api/ps with something rae cannot read"),
        (LOADED, httpx.Response(200, json={"models": []}), r"does not list it in /api/ps"),
        (httpx.ReadTimeout("slow"), loaded(65_536), r"did not load 'qwen3:4b' within 180s"),
        (httpx.ConnectError("refused"), loaded(65_536), r"could not be reached to load 'qwen3:4b'"),
    ],
)
async def test_a_context_check_that_cannot_be_done_stops_the_run_with_why(monkeypatch: pytest.MonkeyPatch, generate, ps, reason):
    monkeypatch.setattr(ollama_runtime, "_PROBE_RETRY_SECONDS", 0.2)
    ollama_sequence(monkeypatch, generate, ps)
    status = ollama_runtime.OllamaStatus(base_url="http://127.0.0.1:11434", models=_models())

    with patch.object(ollama_runtime, "ensure_ollama_models", new=AsyncMock(return_value=status)):
        with pytest.raises(ollama_runtime.OllamaSetupError, match=reason):
            await ollama_runtime.prepare_ollama_model("qwen3:4b")


@pytest.mark.asyncio
async def test_a_passing_failure_to_list_the_running_models_is_retried(monkeypatch: pytest.MonkeyPatch):
    asked = ollama_sequence(monkeypatch, LOADED, httpx.Response(503), httpx.ConnectError("reset"), loaded(65_536))
    status = ollama_runtime.OllamaStatus(base_url="http://127.0.0.1:11434", models=_models())

    with patch.object(ollama_runtime, "ensure_ollama_models", new=AsyncMock(return_value=status)):
        setup = await ollama_runtime.prepare_ollama_model("qwen3:4b")

    assert setup.runtime_context_length == 65_536
    assert asked == ["/api/generate", "/api/ps", "/api/ps", "/api/ps"]


@pytest.mark.asyncio
async def test_an_ollama_address_with_credentials_is_never_shown_with_them(monkeypatch: pytest.MonkeyPatch):
    ollama_sequence(monkeypatch, LOADED, loaded(4096))
    status = ollama_runtime.OllamaStatus(base_url=f"https://rae:{SECRET}@gpu.example/ollama", models=_models())

    with patch.object(ollama_runtime, "ensure_ollama_models", new=AsyncMock(return_value=status)):
        with pytest.raises(ollama_runtime.OllamaSetupError) as refused:
            await ollama_runtime.prepare_ollama_model("qwen3:4b")

    assert SECRET not in str(refused.value) and "https://gpu.example/ollama" in str(refused.value)


@pytest.mark.asyncio
async def test_a_load_error_without_a_json_object_still_stops_the_run(monkeypatch: pytest.MonkeyPatch):
    ollama_answers(monkeypatch, httpx.Response(500, json=["out of memory"]), loaded(None))
    status = ollama_runtime.OllamaStatus(base_url="http://127.0.0.1:11434", models=_models())

    with patch.object(ollama_runtime, "ensure_ollama_models", new=AsyncMock(return_value=status)):
        with pytest.raises(ollama_runtime.OllamaSetupError, match=r"could not load 'qwen3:4b': HTTP 500"):
            await ollama_runtime.prepare_ollama_model("qwen3:4b")


def test_opencode_is_told_the_context_ollama_really_runs_the_model_with(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("OPENCODE_CONFIG_CONTENT", raising=False)
    status = ollama_runtime.OllamaStatus(base_url="http://127.0.0.1:11434", models=_models())
    setup = ollama_runtime.OllamaProviderSetup(status=status, model=status.models[0], runtime_context_length=65_536)

    config = json.loads(ollama_opencode.opencode_ollama_env(setup)["OPENCODE_CONFIG_CONTENT"])

    assert config["providers"]["ollama"]["models"]["qwen3:4b"]["limit"] == {"context": 65_536, "output": 8192}


def setup_for(base_url: str = "http://127.0.0.1:11434", allocated: int | None = None) -> ollama_runtime.OllamaProviderSetup:
    status = ollama_runtime.OllamaStatus(base_url=base_url, models=_models(), started=allocated is not None, allocated_context_length=allocated)
    return ollama_runtime.OllamaProviderSetup(status=status, model=status.models[0])


def test_the_checked_ollama_is_always_named_so_a_users_provider_cannot_redirect_the_run(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"providers":{"ollama":{"settings":{"baseURL":"http://other-box:11434/v1"}}}}')

    config = json.loads(ollama_opencode.opencode_ollama_env(setup_for())["OPENCODE_CONFIG_CONTENT"])

    assert config["providers"]["ollama"]["settings"] == {"baseURL": "http://127.0.0.1:11434/v1"}
    # A model's own address would win over the provider's.
    assert config["providers"]["ollama"]["models"]["qwen3:4b"]["settings"] == {"baseURL": "http://127.0.0.1:11434/v1"}


def test_another_ollama_address_is_given_to_opencode_with_the_users_own_config(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"plugins":["example"],"providers":{"custom":{"name":"Custom"}}}')

    config = json.loads(ollama_opencode.opencode_ollama_env(setup_for("http://gpu-box:11434"))["OPENCODE_CONFIG_CONTENT"])

    assert config["plugins"] == ["example"]
    assert config["providers"]["custom"] == {"name": "Custom"}
    assert config["providers"]["ollama"]["settings"] == {"baseURL": "http://gpu-box:11434/v1"}
    assert config["providers"]["ollama"]["models"]["qwen3:4b"]["settings"] == {"baseURL": "http://gpu-box:11434/v1"}


def test_the_context_rae_gave_ollama_caps_what_opencode_uses(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("OPENCODE_CONFIG_CONTENT", raising=False)

    config = json.loads(ollama_opencode.opencode_ollama_env(setup_for(allocated=65_536))["OPENCODE_CONFIG_CONTENT"])

    assert config["providers"]["ollama"]["models"]["qwen3:4b"]["limit"] == {"context": 65_536, "output": 8192}


def test_a_users_config_rae_cannot_merge_into_is_refused(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"providers": []}')
    with pytest.raises(ollama_runtime.OllamaSetupError, match="'providers' must be a JSON object"):
        ollama_opencode.opencode_ollama_env(setup_for("http://gpu-box:11434"))


def found(name: str, base_url: str = "http://127.0.0.1:11434/v1") -> dict:
    """A model OpenCode has found on an Ollama, with the package and address it uses."""
    package = "@opencode/ai/providers/openai-compatible"
    return {"id": name, "providerID": "ollama", "package": package, "settings": {"baseURL": base_url}}


def catalog_client(*answers: list[dict]) -> AsyncMock:
    """A client whose /api/model answers in turn with each list, as OpenCode does while it finds Ollama's models."""
    pending = list(answers)

    async def get(path: str, **_: object) -> MagicMock:
        response = MagicMock()
        response.raise_for_status = MagicMock()
        models = pending[0] if path == "/api/model" else []
        if path == "/api/model" and len(pending) > 1:
            pending.pop(0)
        response.json.return_value = {"data": models if path != "/api/model/default" else None}
        return response

    client = AsyncMock()
    client.get = AsyncMock(side_effect=get)
    return client


@pytest.mark.asyncio
async def test_opencode_listing_the_model_is_enough(monkeypatch: pytest.MonkeyPatch):
    client = catalog_client([found("qwen3:4b")])
    await ollama_opencode.validate_opencode_ollama_provider(client, "qwen3:4b", wait=0)


@pytest.mark.asyncio
async def test_rae_waits_for_opencode_to_find_the_model(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ollama_runtime.asyncio, "sleep", AsyncMock())
    named_only = {"id": "qwen3:4b", "providerID": "ollama"}  # listed from config, not found yet
    client = catalog_client([], [named_only], [found("qwen3:4b")])
    await ollama_opencode.validate_opencode_ollama_provider(client, "qwen3:4b", wait=60)
    assert sum(1 for c in client.get.await_args_list if c.args[0] == "/api/model") == 3


@pytest.mark.asyncio
async def test_a_server_sending_the_model_to_another_ollama_is_refused():
    client = catalog_client([found("qwen3:4b", "http://other-box:11434/v1")])
    with pytest.raises(ollama_runtime.OllamaSetupError, match="sends ollama/qwen3:4b to http://other-box:11434/v1"):
        await ollama_opencode.validate_opencode_ollama_provider(client, "qwen3:4b", wait=0, base_url="http://127.0.0.1:11434")


def test_the_users_own_model_settings_are_kept(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"providers":{"ollama":{"models":{"qwen3:4b":{"settings":{"compaction":{"auto":false}}}}}}}')

    config = json.loads(ollama_opencode.opencode_ollama_env(setup_for())["OPENCODE_CONFIG_CONTENT"])

    assert config["providers"]["ollama"]["models"]["qwen3:4b"]["settings"] == {
        "compaction": {"auto": False},
        "baseURL": "http://127.0.0.1:11434/v1",
    }


@pytest.mark.asyncio
async def test_a_model_opencode_never_lists_says_where_it_looked():
    client = catalog_client([{"id": "other", "providerID": "ollama"}])
    with pytest.raises(ollama_runtime.OllamaSetupError, match="OpenCode does not list ollama/qwen3:4b"):
        await ollama_opencode.validate_opencode_ollama_provider(client, "qwen3:4b", wait=0)


def test_stop_managed_ollama_server():
    process = MagicMock()
    process.poll.return_value = None
    ollama_runtime._PROCESS = process
    ollama_runtime._PROCESS_URL = "http://127.0.0.1:11434"
    ollama_runtime._PROCESS_CONTEXT_LENGTH = 65_536

    ollama_runtime.stop_managed_ollama_server()

    process.terminate.assert_called_once_with()
    process.wait.assert_called_once_with(timeout=3)
    assert ollama_runtime._PROCESS_CONTEXT_LENGTH is None


@pytest.mark.asyncio
@pytest.mark.parametrize("installed,chosen", [(("ollama/abc:latest", "qwen3:4b"), "ollama/abc:latest"), (("qwen3:4b",), "qwen3:4b")])
async def test_an_installed_model_s_full_name_wins_over_the_name_without_its_prefix(monkeypatch: pytest.MonkeyPatch, installed, chosen):
    ollama_sequence(monkeypatch, LOADED, httpx.Response(200, json={"models": [{"name": chosen, "context_length": 65_536}]}))
    models = tuple(
        ollama_runtime.OllamaModel(name=name, size=1, capabilities=("tools",), context_length=262_144) for name in installed
    )
    status = ollama_runtime.OllamaStatus(base_url="http://127.0.0.1:11434", models=models)
    wanted = "ollama/abc:latest" if chosen == "ollama/abc:latest" else "ollama/qwen3:4b"

    with patch.object(ollama_runtime, "ensure_ollama_models", new=AsyncMock(return_value=status)):
        setup = await ollama_runtime.prepare_ollama_model(wanted)

    assert setup.model.name == chosen


def test_an_address_that_cannot_be_started_is_shown_without_its_credentials():
    with pytest.raises(ollama_runtime.OllamaSetupError) as refused:
        ollama_runtime._server_address(f"https://rae:{SECRET}@gpu.example/ollama?token={OTHER}")
    assert SECRET not in str(refused.value) and OTHER not in str(refused.value) and "token" not in str(refused.value)


def mock_async_client(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    real = httpx.AsyncClient

    class Client(real):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(ollama_runtime.httpx, "AsyncClient", Client)


@pytest.mark.asyncio
async def test_ensure_ollama_models_retries_a_rate_limited_tags_answer(monkeypatch: pytest.MonkeyPatch):
    calls = {"tags": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            calls["tags"] += 1
            if calls["tags"] == 1:
                return httpx.Response(429, headers={"Retry-After": "0"})
            return httpx.Response(200, json=_tags_payload())
        if request.url.path == "/api/show":
            return httpx.Response(200, json=_show_payload(json.loads(request.content)["model"]))
        return httpx.Response(404)

    mock_async_client(monkeypatch, handler)
    status = await ollama_runtime.ensure_ollama_models()

    assert calls["tags"] == 2
    assert [model.name for model in status.models] == ["qwen3:4b", "tiny:no-tools", "tools:short-context"]


@pytest.mark.asyncio
async def test_a_rate_limited_model_load_is_retried(monkeypatch: pytest.MonkeyPatch):
    calls = {"generate": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/generate":
            calls["generate"] += 1
            if calls["generate"] == 1:
                return httpx.Response(429, headers={"Retry-After": "0"})
            return httpx.Response(200, json={"done_reason": "load"})
        return loaded(65_536)

    mock_async_client(monkeypatch, handler)
    status = ollama_runtime.OllamaStatus(base_url="http://127.0.0.1:11434", models=_models())
    with patch.object(ollama_runtime, "ensure_ollama_models", new=AsyncMock(return_value=status)):
        setup = await ollama_runtime.prepare_ollama_model("qwen3:4b")

    assert calls["generate"] == 2
    assert setup.runtime_context_length == 65_536


@pytest.mark.asyncio
async def test_a_model_load_that_stays_rate_limited_reports_attempts(monkeypatch: pytest.MonkeyPatch):
    calls = {"generate": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/generate":
            calls["generate"] += 1
            return httpx.Response(429, headers={"Retry-After": "0"})
        return loaded(65_536)

    mock_async_client(monkeypatch, handler)
    status = ollama_runtime.OllamaStatus(base_url="http://127.0.0.1:11434", models=_models())
    with patch.object(ollama_runtime, "ensure_ollama_models", new=AsyncMock(return_value=status)):
        with pytest.raises(ollama_runtime.OllamaSetupError, match=r"HTTP 429 after 3 attempts"):
            await ollama_runtime.prepare_ollama_model("qwen3:4b")

    assert calls["generate"] == 3
