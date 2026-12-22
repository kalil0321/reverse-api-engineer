"""`engineer --isolated` end to end against an Ollama in memory: what reaches the model, what is written, what is not."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from click.testing import CliRunner

from reverse_api import cli, context, isolated_engineer
from tests.fake_secrets import fake_secret
from tests.test_traffic import Canaries, entry

MODEL = "qwen3-coder:30b"
CLIENT = 'import os\n\nimport httpx\n\n\ndef search(q: str) -> dict:\n    token = os.environ["ACME_API_TOKEN"]\n    return {}\n'


class FakeOllama:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, Any]] = []
        self.models: list[dict[str, Any]] = [{"name": MODEL, "model": MODEL, "size": 1}]
        self.shown: dict[str, Any] = {"model_info": {"qwen3moe.context_length": 262_144}}
        self.answer: Any = {
            "files": [
                {"name": "api_client.py", "content": CLIENT},
                {"name": "README.md", "content": "# Acme\n"},
                {"name": ".env.example", "content": "ACME_API_TOKEN=\n"},
                {"name": "requirements.txt", "content": "httpx\n"},
            ],
            "summary": "search",
        }
        self.done_reason = "stop"
        self.down = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, request.url.path, body))
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": self.models})
        if request.url.path == "/api/show":
            return httpx.Response(200, json=self.shown)
        if request.url.path == "/api/chat":
            text = self.answer if isinstance(self.answer, str) else json.dumps(self.answer)
            half = len(text) // 2
            lines = [
                {"message": {"role": "assistant", "content": text[:half]}, "done": False},
                {"message": {"role": "assistant", "content": text[half:]}, "done": False},
                {
                    "message": {"role": "assistant", "content": ""},
                    "done": True,
                    "done_reason": self.done_reason,
                    "prompt_eval_count": 1200,
                    "eval_count": 300,
                },
            ]
            return httpx.Response(200, content="\n".join(json.dumps(line) for line in lines).encode())
        return httpx.Response(404)

    def sent(self) -> str:
        return json.dumps([r[2] for r in self.requests])

    def chat(self) -> dict[str, Any]:
        return next(r[2] for r in self.requests if r[1] == "/api/chat")


@pytest.fixture
def ollama(monkeypatch) -> FakeOllama:
    fake = FakeOllama()
    monkeypatch.setattr(isolated_engineer, "_transport", httpx.MockTransport(fake.handle))
    monkeypatch.setenv("RAE_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    context.config_manager.set("isolated", True)
    context.config_manager.set("isolated_model", MODEL)
    return fake


def capture(tmp_path: Path, entries: list[dict[str, Any]], run_id: str = "abc123") -> str:
    har_dir = tmp_path / "har" / run_id
    har_dir.mkdir(parents=True)
    (har_dir / "recording.har").write_text(json.dumps({"log": {"entries": entries}}))
    context.session_manager.add_run(run_id, "the search api", paths={"har_dir": str(har_dir)})
    return run_id


@pytest.fixture
def run(tmp_path) -> tuple[str, Canaries]:
    c = Canaries()
    token, email = c.alpha(), c.add(f"{c.name()}@x.example")
    entries = [
        entry(
            "GET",
            f"https://app.example.com/api/search?q={c.name()}&user={email}",
            headers={"Authorization": f"Bearer {token}", "Cookie": f"sid={c.alpha()}"},
            body=json.dumps({"hits": [{"title": c.name(), "author": email}], "total": 3}),
        )
    ]
    return capture(tmp_path, entries), c


def engineer(*args: str) -> Any:
    return CliRunner().invoke(cli.engineer, list(args))


def test_the_model_gets_the_structure_and_none_of_the_values_and_the_client_is_written(ollama, run, tmp_path, monkeypatch):
    run_id, canaries = run
    history = copy.deepcopy(context.session_manager.history)
    monkeypatch.chdir(tmp_path)

    result = engineer(run_id, "--json")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["status"] == "ok" and payload["prompt"] is None
    assert payload["usage"]["input_tokens"] == 1200 and payload["usage"]["total_cost_usd"] == 0.0
    client = Path(payload["script_path"])
    assert client.read_text() == CLIENT and (client.parent / ".env.example").read_text() == "ACME_API_TOKEN=\n"
    assert canaries.leaked(ollama.sent()) == []
    chat = ollama.chat()
    assert chat["model"] == MODEL and chat["stream"] is True and chat["think"] is False and chat["format"]["required"] == ["files"]
    user = chat["messages"][1]["content"]
    assert "Goal: the search api" in user and "https://app.example.com/api/search" in user and "Bearer <CREDENTIAL>" in user
    assert [path for _, path, _ in ollama.requests] == ["/api/tags", "/api/show", "/api/chat"]
    # Nothing else is kept or copied: no ./scripts, no history change, no conversation saved.
    assert not (tmp_path / "scripts").exists()
    assert context.session_manager.history == history
    assert not any(p.name == "messages" for p in Path(context.config_manager.config_path.parent).rglob("*"))


def test_in_a_terminal_it_says_what_it_does_and_that_nothing_runs(ollama, run):
    result = engineer(run[0])
    output = " ".join((result.output + result.stderr).split())
    assert result.exit_code == 0, output
    assert "isolated · qwen3-coder:30b on http://127.0.0.1:11434 · 1 endpoints of https://app.example.com" in output
    assert "review the client before you run it" in output


def test_a_prompt_adds_to_the_goal_and_fresh_replaces_it(ollama, run):
    engineer(run[0], "-p", "add paging", "--json")
    assert "Goal: the search api\nAlso: add paging" in ollama.chat()["messages"][1]["content"]
    ollama.requests.clear()
    engineer(run[0], "-p", "only the hits", "--fresh", "--json")
    assert "Goal: only the hits\n" in ollama.chat()["messages"][1]["content"]


def test_m_picks_the_local_model(ollama, run):
    ollama.models.append({"name": "qwen3:8b", "model": "qwen3:8b"})
    assert engineer(run[0], "-m", "qwen3:8b", "--json").exit_code == 0
    assert ollama.chat()["model"] == "qwen3:8b"


@pytest.mark.parametrize(
    ("setup", "kind", "message"),
    [
        (lambda f: f.models.__setitem__(0, {"name": MODEL, "remote_host": "https://ollama.com:443"}), "config_invalid", "is an Ollama cloud model"),
        (lambda f: f.shown.__setitem__("remote_model", "qwen3-coder:480b"), "config_invalid", "is an Ollama cloud model"),
        (lambda f: f.models.clear(), "config_invalid", "is not in your Ollama: pull it first with `ollama pull qwen3-coder:30b`"),
        (lambda f: setattr(f, "down", True), "network", "Ollama does not answer on this machine"),
        (lambda f: f.shown.__setitem__("model_info", {"x.context_length": 1_000}), "engine_failure", "has 1,000"),
        (lambda f: setattr(f, "done_reason", "length"), "engine_failure", "ran out of room"),
        (lambda f: setattr(f, "answer", "not json"), "engine_failure", "not the JSON it was asked for"),
        (lambda f: setattr(f, "answer", {"files": [{"name": "README.md", "content": "x"}]}), "engine_failure", "has no api_client.py"),
    ],
)
def test_what_cannot_be_done_locally_is_refused_and_nothing_is_written(ollama, run, setup, kind, message):
    setup(ollama)
    result = engineer(run[0], "--json")
    payload = json.loads(result.stdout)
    assert result.exit_code != 0 and payload["error_kind"] == kind and message in payload["error"]
    assert not (Path(context.config_manager.config_path.parent) / "runs" / "scripts" / run[0] / "api_client.py").exists()


def test_a_cloud_model_is_refused_before_ollama_is_asked_anything(ollama, run):
    payload = json.loads(engineer(run[0], "-m", "gpt-oss:120b-cloud", "--json").stdout)
    assert payload["error_kind"] == "config_invalid" and ollama.requests == []


def test_an_ollama_off_this_machine_is_refused_before_any_request(ollama, run, monkeypatch):
    monkeypatch.setenv("RAE_OLLAMA_BASE_URL", "http://gpu.example.com:11434")
    payload = json.loads(engineer(run[0], "--json").stdout)
    assert payload["error_kind"] == "config_invalid" and "on this machine" in payload["error"] and ollama.requests == []


def test_a_client_with_a_hardcoded_secret_is_not_written(ollama, run):
    leaked = 'HEADERS = {"Authorization": "Bearer ' + fake_secret() * 2 + '"}\n'
    ollama.answer = {"files": [{"name": "api_client.py", "content": leaked}]}
    payload = json.loads(engineer(run[0], "--json").stdout)
    assert payload["error_kind"] == "secret_in_output"
    scripts = Path(context.config_manager.config_path.parent) / "runs" / "scripts" / run[0]
    assert not (scripts / "api_client.py").exists() and not list(scripts.parent.glob(".isolated-*"))


def test_only_the_files_asked_for_are_written(ollama, run):
    ollama.answer["files"] += [
        {"name": "../evil.py", "content": "x"},
        {"name": ".env", "content": "ACME_API_TOKEN=x"},
        {"name": "run.sh", "content": "rm -rf /"},
        {"name": "sub/api_client.py", "content": "x"},
    ]
    payload = json.loads(engineer(run[0], "--json").stdout)
    written = sorted(p.name for p in Path(payload["script_path"]).parent.iterdir())
    assert written == [".env.example", "README.md", "api_client.py", "requirements.txt"]
    assert not (Path(payload["script_path"]).parent.parent / "evil.py").exists()


def test_a_capture_with_no_api_traffic_is_refused(ollama, tmp_path):
    run_id = capture(tmp_path, [entry("GET", "https://a.example/app.js", mime="application/javascript", body="x")], "static1")
    payload = json.loads(engineer(run_id, "--json").stdout)
    assert payload["error_kind"] == "engine_failure" and "no API traffic" in payload["error"] and ollama.requests == []


def test_allowed_origins_keep_other_sites_out_of_the_prompt(ollama, tmp_path):
    entries = [entry("GET", "https://app.example.com/api/a", body='{"a": 1}'), entry("GET", "https://tracker.example.net/collect", body='{"b": 1}')]
    run_id = capture(tmp_path, entries, "two1")
    context.config_manager.set("allowed_origins", ["https://app.example.com"])
    result = engineer(run_id)
    assert result.exit_code == 0
    assert "tracker.example.net" not in json.dumps(ollama.chat())
    # The user is told which sites were left out, so they can allow the ones the client needs.
    assert "left out 1 requests to other sites, such as https://tracker.example.net" in " ".join((result.output + result.stderr).split())


def test_its_dry_run_says_it_would_run(ollama, run):
    result = engineer(run[0], "--dry-run")
    payload = json.loads(result.stdout)
    assert result.exit_code == 0, payload and ollama.requests == []
    assert {c["name"]: c["status"] for c in payload["checks"]} == {
        "isolated": "ok",
        "run": "ok",
        "har": "ok",
        "isolated:model": "ok",
        "isolated:engineer": "ok",
    }


def test_the_request_never_goes_through_a_proxy(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:8080")
    with isolated_engineer._client("http://127.0.0.1:11434") as client:
        assert client.trust_env is False
