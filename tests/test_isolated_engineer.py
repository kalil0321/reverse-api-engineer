"""`engineer --isolated` end to end against an Ollama in memory: what reaches the model, what is written, what is not."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from click.testing import CliRunner

from reverse_api.cli import commands as cli
from reverse_api.cli import start as cli_start
from reverse_api.isolation import engineer as isolated_engineer
from reverse_api.runs import context
from tests.fake_secrets import fake_secret
from tests.test_traffic import Canaries, entry

MODEL = "qwen3-coder:30b"
CLIENT = 'import os\n\nimport httpx\n\n\ndef search(q: str) -> dict:\n    token = os.environ["ACME_API_TOKEN"]\n    return {}\n'


class FakeOllama:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, Any]] = []
        self.models: list[dict[str, Any]] = [{"name": MODEL, "model": MODEL, "size": 1}]
        self.shown: dict[str, Any] = {"model_info": {"general.architecture": "qwen3moe", "qwen3moe.context_length": 262_144}}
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
        self.finished = True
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
            lines: list[dict[str, Any]] = [
                {"message": {"role": "assistant", "content": text[:half]}, "done": False},
                {"message": {"role": "assistant", "content": text[half:]}, "done": False},
            ]
            if self.finished:
                end = {"done": True, "done_reason": self.done_reason, "prompt_eval_count": 1200, "eval_count": 300}
                lines.append({"message": {"role": "assistant", "content": ""}, **end})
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


def home() -> Path:
    return context.config_manager.config_path.parent


def scripts(run_id: str) -> Path:
    return home() / "runs" / "scripts" / run_id


def capture(tmp_path: Path, entries: list[dict[str, Any]], run_id: str = "abc123", *, in_history: bool = True) -> str:
    har_dir = tmp_path / "har" / run_id
    har_dir.mkdir(parents=True)
    (har_dir / "recording.har").write_text(json.dumps({"log": {"entries": entries}}))
    if in_history:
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


def tree(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {str(p.relative_to(root)): p.read_bytes() if p.is_file() else b"" for p in sorted(root.rglob("*"))}


def engineer(*args: str) -> Any:
    return CliRunner().invoke(cli.engineer, list(args))


def test_the_model_gets_the_structure_and_none_of_the_values_and_the_client_is_written(ollama, run, tmp_path, monkeypatch):
    run_id, canaries = run
    instruction = fake_secret("p")
    history_file = home() / "history.json"
    history = history_file.read_bytes()
    monkeypatch.chdir(tmp_path)

    result = engineer(run_id, "-p", instruction, "--json")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["status"] == "ok" and payload["prompt"] is None and instruction not in result.stdout
    assert payload["usage"]["input_tokens"] == 1200 and payload["usage"]["total_cost_usd"] == 0.0
    client = Path(payload["script_path"])
    assert client == scripts(run_id) / "isolated" / "api_client.py"
    assert client.read_text() == CLIENT and (client.parent / ".env.example").read_text() == "ACME_API_TOKEN=\n"
    assert canaries.leaked(ollama.sent()) == []
    chat = ollama.chat()
    assert chat["model"] == MODEL and chat["stream"] is True and chat["think"] is False and chat["format"]["required"] == ["files"]
    user = chat["messages"][1]["content"]
    assert "Goal: the search api" in user and "https://app.example.com/api/search" in user and "Bearer <CREDENTIAL>" in user
    assert [path for _, path, _ in ollama.requests] == ["/api/tags", "/api/show", "/api/chat"]
    # Nothing else is kept or copied: no ./scripts, no history change, no conversation saved, no staging left.
    assert not (tmp_path / "scripts").exists()
    assert history_file.read_bytes() == history
    assert not any(p.name == "messages" or p.name.startswith(".isolated") for p in home().rglob("*"))


def test_a_rate_limited_ollama_is_retried_and_the_client_is_written(ollama, run, monkeypatch):
    real = ollama.handle
    calls = {"chat": 0}

    def handle(request):
        if request.url.path == "/api/chat":
            calls["chat"] += 1
            if calls["chat"] == 1:
                return httpx.Response(429, headers={"Retry-After": "0"}, text="busy")
        return real(request)

    monkeypatch.setattr(isolated_engineer, "_transport", httpx.MockTransport(handle))
    result = engineer(run[0], "--json")

    assert result.exit_code == 0, result.output
    assert calls["chat"] == 2
    assert Path(json.loads(result.stdout)["script_path"]).read_text() == CLIENT


def test_a_rate_limited_ollama_that_stays_limited_reports_attempts_and_elapsed(ollama, run, monkeypatch):
    def handle(request):
        if request.url.path == "/api/chat":
            return httpx.Response(429, headers={"Retry-After": "0"}, text="busy")
        return ollama.handle(request)

    monkeypatch.setattr(isolated_engineer, "_transport", httpx.MockTransport(handle))
    payload = json.loads(engineer(run[0], "--json").stdout)

    assert payload["error_kind"] == "engine_failure"
    assert "HTTP 429" in payload["error"] and "after 3 attempts" in payload["error"]


def test_a_rate_limited_tags_check_is_retried(ollama, run, monkeypatch):
    real = ollama.handle
    calls = {"tags": 0}

    def handle(request):
        if request.url.path == "/api/tags":
            calls["tags"] += 1
            if calls["tags"] == 1:
                return httpx.Response(429, headers={"Retry-After": "0"}, text="busy")
        return real(request)

    monkeypatch.setattr(isolated_engineer, "_transport", httpx.MockTransport(handle))
    result = engineer(run[0], "--json")

    assert result.exit_code == 0, result.output
    assert calls["tags"] == 2


def test_the_stream_reports_progress_and_the_result_without_the_prompt(ollama, run):
    instruction = fake_secret("p")
    result = engineer(run[0], "-p", instruction, "--json-stream")
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert [e["event"] for e in events] == ["progress", "success", "result"] and result.exit_code == 0
    assert instruction not in result.stdout


def test_in_a_terminal_it_says_what_it_does_and_never_opens_the_session(ollama, run, monkeypatch):
    monkeypatch.setattr(cli_start, "in_terminal", lambda: True)
    monkeypatch.setattr("reverse_api.repl.entry.Session", lambda *a, **k: pytest.fail("the session opened"))
    result = CliRunner().invoke(cli.main, ["engineer", run[0]])
    output = " ".join((result.output + result.stderr).split())
    assert result.exit_code == 0, output
    assert "isolated \u00b7 qwen3-coder:30b on http://127.0.0.1:11434 \u00b7 1 endpoints of https://app.example.com" in output
    assert "review the client before you run it" in output


def test_a_prompt_adds_to_the_goal_and_fresh_replaces_it(ollama, run):
    assert engineer(run[0], "-p", "add paging", "--json").exit_code == 0
    assert "Goal: the search api\nAlso: add paging\n" in ollama.chat()["messages"][1]["content"]
    ollama.requests.clear()
    assert engineer(run[0], "-p", "only the hits", "--fresh", "--json").exit_code == 0
    user = ollama.chat()["messages"][1]["content"]
    assert "Goal: only the hits\n" in user and "the search api" not in user and "Also:" not in user


def test_m_picks_the_local_model_and_an_untagged_name_is_its_latest(ollama, run):
    ollama.models.append({"name": "qwen3", "model": "qwen3"})
    assert engineer(run[0], "-m", "qwen3:latest", "--json").exit_code == 0
    assert ollama.chat()["model"] == "qwen3:latest"


def test_the_context_is_the_models_own_architectures(ollama, run):
    ollama.shown = {"model_info": {"general.architecture": "qwen3", "qwen3.context_length": 20_000, "other.context_length": 131_072}}
    assert engineer(run[0], "--json").exit_code == 0
    assert ollama.chat()["options"]["num_ctx"] <= 20_000


def test_a_client_written_earlier_without_isolation_is_left_as_it_was(ollama, run):
    earlier = scripts(run[0])
    earlier.mkdir(parents=True)
    (earlier / "api_client.py").write_text("print('mine')\n")
    (earlier / ".env").write_text("ACME_API_TOKEN=" + fake_secret() * 2 + "\n")
    before = tree(earlier)
    assert engineer(run[0], "--json").exit_code == 0
    assert {k: v for k, v in tree(earlier).items() if not k.startswith("isolated")} == before
    assert engineer(run[0], "--json").exit_code == 0  # a second run replaces its own folder
    assert sorted(p.name for p in (earlier / "isolated").iterdir()) == [".env.example", "README.md", "api_client.py", "requirements.txt"]


def _cloud_tag(f: FakeOllama) -> None:
    f.models[0] = {"name": MODEL, "remote_host": "https://ollama.com:443"}


def _nul_readme(f: FakeOllama) -> None:
    f.answer["files"][1] = {"name": "README.md", "content": "a\x00b"}


@pytest.mark.parametrize(
    ("setup", "kind", "message"),
    [
        (_cloud_tag, "config_invalid", "is an Ollama cloud model"),
        (lambda f: f.shown.__setitem__("remote_model", "qwen3-coder:480b"), "config_invalid", "is an Ollama cloud model"),
        (lambda f: setattr(f, "shown", {"error": "failed"}), "engine_failure", "could not describe"),
        (lambda f: setattr(f, "shown", {}), "engine_failure", "could not describe"),
        (lambda f: f.models.clear(), "config_invalid", "is not in your Ollama: pull it first with `ollama pull qwen3-coder:30b`"),
        (lambda f: setattr(f, "down", True), "network", "Ollama does not answer on this machine"),
        (lambda f: setattr(f, "shown", {"model_info": {"x.context_length": 1_000}}), "engine_failure", "has 1,000"),
        (lambda f: setattr(f, "done_reason", "length"), "engine_failure", "ran out of room"),
        (lambda f: setattr(f, "finished", False), "engine_failure", "ended before it was complete"),
        (lambda f: setattr(f, "answer", "not json"), "engine_failure", "not the JSON it was asked for"),
        (lambda f: setattr(f, "answer", {"files": [{"name": "README.md", "content": "x"}]}), "engine_failure", "has no api_client.py"),
        (_nul_readme, "engine_failure", "not a text file"),
        (lambda f: setattr(f, "answer", {"files": 3}), "engine_failure", "has no files"),
    ],
)
def test_what_cannot_be_done_locally_is_refused_and_nothing_is_written(ollama, run, setup, kind, message):
    setup(ollama)
    before = tree(home() / "runs")
    result = engineer(run[0], "--json")
    payload = json.loads(result.stdout)
    assert result.exit_code == 1 and payload["error_kind"] == kind and message in payload["error"]
    assert tree(home() / "runs") == before


@pytest.mark.parametrize(
    "model",
    [
        "gpt-oss:120b-cloud",
        "kimi-k2-cloud:latest",
        "gemma4:cloud@sha256:0123456789abcdef",
    ],
)
def test_a_cloud_model_is_refused_before_ollama_is_asked_anything(ollama, run, model):
    payload = json.loads(engineer(run[0], "-m", model, "--json").stdout)
    assert payload["error_kind"] == "config_invalid"
    assert ollama.requests == []


def test_an_ollama_off_this_machine_is_refused_before_any_request(ollama, run, monkeypatch):
    monkeypatch.setenv("RAE_OLLAMA_BASE_URL", "http://gpu.example.com:11434")
    payload = json.loads(engineer(run[0], "--json").stdout)
    assert payload["error_kind"] == "config_invalid" and "on this machine" in payload["error"]
    assert ollama.requests == []


def test_a_client_with_a_hardcoded_secret_is_not_written(ollama, run):
    leaked = 'HEADERS = {"Authorization": "Bearer ' + fake_secret() * 2 + '"}\n'
    ollama.answer = {"files": [{"name": "api_client.py", "content": leaked}]}
    before = tree(home() / "runs")
    payload = json.loads(engineer(run[0], "--json").stdout)
    assert payload["error_kind"] == "secret_in_output"
    assert tree(home() / "runs") == before


@pytest.mark.parametrize("name", ["README.md", ".env.example"])
@pytest.mark.parametrize("blank", [False, True])
def test_an_incomplete_answer_keeps_the_previous_isolated_client(ollama, run, name, blank):
    assert engineer(run[0], "--json").exit_code == 0
    before = tree(scripts(run[0]))
    files = ollama.answer["files"]
    if blank:
        next(f for f in files if f["name"] == name)["content"] = " \n"
    else:
        ollama.answer["files"] = [f for f in files if f["name"] != name]
    result = engineer(run[0], "--json")
    payload = json.loads(result.stdout)
    assert result.exit_code == 1 and payload["error_kind"] == "engine_failure" and name in payload["error"]
    assert tree(scripts(run[0])) == before


@pytest.mark.parametrize(
    "language,read",
    [
        ("python", 'os.getenv("SHOP_TOKEN")'), ("python", 'os.environ.get("SHOP_KEY")'),
        ("javascript", "process.env.SHOP_TOKEN"), ("typescript", 'process.env["SHOP_COOKIE"]'),
        ("powershell", "$env:SHOP_PASSWORD"), ("php", '$_ENV["SHOP_SECRET"]'), ("ruby", 'ENV.fetch("SHOP_AUTH")'),
        ("go", 'os.LookupEnv("SHOP_KEY")'), ("java", 'System.getenv("SHOP_TOKEN")'),
        ("csharp", 'Environment.GetEnvironmentVariable("SHOP_TOKEN")'), ("c", 'getenv("SHOP_TOKEN")'),
    ],
)
def test_credential_reads_need_an_example(ollama, run, language, read):
    context.config_manager.set("output_language", language)
    name = isolated_engineer._client_filename(language)
    ollama.answer["files"] = [{"name": name, "content": read}, {"name": "README.md", "content": "Usage"}]
    result = engineer(run[0], "--json")
    assert result.exit_code == 1 and ".env.example" in json.loads(result.stdout)["error"]


def test_public_client_needs_no_example(ollama, run):
    ollama.answer["files"] = [{"name": "api_client.py", "content": 'os.getenv("SHOP_REGION")'}, {"name": "README.md", "content": "Usage"}]
    assert engineer(run[0], "--json").exit_code == 0


def test_a_linked_scripts_folder_is_not_written_through(ollama, run, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    scripts(run[0]).parent.mkdir(parents=True)
    try:
        scripts(run[0]).symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("creating symlinks needs a privilege here")
    payload = json.loads(engineer(run[0], "--json").stdout)
    assert payload["error_kind"] == "permission_denied"
    assert list(elsewhere.iterdir()) == []


@pytest.mark.parametrize("after_run", [False, True])
def test_an_isolated_run_leaves_a_folder_it_did_not_write_alone(ollama, run, tmp_path, after_run):
    args = (run[0], "-o", str(tmp_path), "--json")
    folder = tmp_path / "scripts" / run[0] / "isolated"
    if after_run:
        assert engineer(*args).exit_code == 0
        folder.rename(tmp_path / "saved")
        ollama.requests.clear()
    folder.mkdir(parents=True)
    (folder / "api_client.py").write_text("mine")
    before = tree(folder.parent)
    result = engineer(*args)
    assert result.exit_code == 1 and json.loads(result.stdout)["error_kind"] == "permission_denied"
    assert tree(folder.parent) == before and ollama.requests == []


def test_an_isolated_run_rechecks_the_folder_after_the_model_answers(ollama, run, monkeypatch):
    folder = scripts(run[0]) / "isolated"

    def handle(request):
        if request.url.path == "/api/chat":
            folder.mkdir(parents=True)
            (folder / "mine.txt").write_text("mine")
        return ollama.handle(request)

    monkeypatch.setattr(isolated_engineer, "_transport", httpx.MockTransport(handle))
    result = engineer(run[0], "--json")
    assert json.loads(result.stdout)["error_kind"] == "permission_denied"
    assert tree(folder) == {"mine.txt": b"mine"}


def test_a_failed_marker_write_restores_the_previous_isolated_client(ollama, run, monkeypatch):
    assert engineer(run[0], "--json").exit_code == 0
    before = tree(scripts(run[0]))
    ollama.answer["files"][0]["content"] = "print('replacement')"
    touch = Path.touch

    def refuse_marker(path, *args, **kwargs):
        if path.name.startswith("isolated.rae-"):
            raise PermissionError
        return touch(path, *args, **kwargs)

    monkeypatch.setattr(Path, "touch", refuse_marker)
    assert engineer(run[0], "--json").exit_code == 1
    assert tree(scripts(run[0])) == before


def test_only_the_files_asked_for_are_written(ollama, run):
    ollama.answer["files"] += [
        {"name": "../evil.py", "content": "x"},
        {"name": ".env", "content": "ACME_API_TOKEN=x"},
        {"name": "run.sh", "content": "rm -rf /"},
        {"name": "sub/api_client.py", "content": "x"},
        {"name": ["api_client.py"], "content": "x"},
    ]
    payload = json.loads(engineer(run[0], "--json").stdout)
    folder = Path(payload["script_path"]).parent
    assert sorted(p.name for p in folder.iterdir()) == [".env.example", "README.md", "api_client.py", "requirements.txt"]
    assert not (folder.parent / "evil.py").exists() and (folder / "api_client.py").read_text() == CLIENT


def test_an_unknown_run_is_a_runtime_error_and_a_run_without_its_har_is_misuse(ollama, tmp_path):
    assert engineer("nope", "--json").exit_code == 1
    context.session_manager.add_run("bare1", "x", paths={"har_dir": str(tmp_path / "none")})
    result = engineer("bare1", "--json")
    assert result.exit_code == 2 and json.loads(result.stdout)["error"] == "run bare1 has no HAR to engineer"


def test_a_run_outside_history_is_found_under_the_output_dir(ollama, tmp_path):
    entries = [entry("GET", "https://app.example.com/api/a", body='{"a": 1}')]
    run_id = capture(tmp_path / "out", entries, "loose1", in_history=False)
    assert engineer(run_id, "-o", str(tmp_path / "out"), "--json").exit_code == 0


def test_a_bad_run_id_is_not_echoed(ollama):
    secret = fake_secret()
    result = engineer(f"https://a.example/?t={secret}", "--json")
    assert secret not in result.stdout and json.loads(result.stdout)["error_kind"] == "misuse"


def test_a_missing_run_id_does_not_echo_the_prompt(ollama):
    instruction = fake_secret("p")
    result = engineer("-p", instruction, "--json")
    assert result.exit_code == 2 and instruction not in result.stdout


def test_a_capture_with_no_api_traffic_is_refused(ollama, tmp_path):
    run_id = capture(tmp_path, [entry("GET", "https://a.example/app.js", mime="application/javascript", body="x")], "static1")
    payload = json.loads(engineer(run_id, "--json").stdout)
    assert payload["error_kind"] == "engine_failure" and "no API traffic" in payload["error"]
    assert ollama.requests == []


def test_a_malformed_har_is_refused_cleanly(ollama, tmp_path):
    har_dir = tmp_path / "har" / "bad1"
    har_dir.mkdir(parents=True)
    (har_dir / "recording.har").write_text('{"log": [1]}')
    context.session_manager.add_run("bad1", "x", paths={"har_dir": str(har_dir)})
    assert "no API traffic" in json.loads(engineer("bad1", "--json").stdout)["error"]


def test_allowed_origins_keep_other_sites_out_of_the_prompt_and_name_them_to_the_user(ollama, tmp_path):
    entries = [entry("GET", "https://app.example.com/api/a", body='{"a": 1}'), entry("GET", "https://tracker.example.net/collect", body='{"b": 1}')]
    run_id = capture(tmp_path, entries, "two1")
    context.config_manager.set("allowed_origins", ["https://app.example.com"])
    result = engineer(run_id)
    assert result.exit_code == 0
    assert "tracker.example.net" not in json.dumps(ollama.chat())
    output = " ".join((result.output + result.stderr).split())
    assert "left out 1 requests to other sites, such as https://tracker.example.net" in output


def test_when_every_request_is_left_out_the_user_still_learns_which_sites(ollama, tmp_path):
    run_id = capture(tmp_path, [entry("GET", "https://api.example.net/v1/a", body='{"a": 1}')], "only1")
    context.config_manager.set("allowed_origins", ["https://app.example.com"])
    result = engineer(run_id)
    output = " ".join((result.output + result.stderr).split())
    assert result.exit_code == 1 and "https://api.example.net" in output and "no API traffic" in output


def test_its_dry_run_says_it_would_run_and_asks_ollama_nothing(ollama, run):
    result = engineer(run[0], "--dry-run", "--fresh")
    payload = json.loads(result.stdout)
    assert result.exit_code == 0, payload
    assert ollama.requests == [] and payload["fresh"] is True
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
