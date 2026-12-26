"""A real Codex, given its commands by a scripted model on this machine: what that model is shown of them."""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from reverse_api.engines.codex import commands, engineer
from reverse_api.engines.registry import SDKS
from reverse_api.engines.runner import run_engine
from tests.fake_secrets import fake_secret

pytest.importorskip("openai_codex")
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX shell")
RUN = "abc123def456"


class ScriptedModel:
    """Asks for one tool call a request, then says it is done. ``asked`` holds what it was sent."""

    def __init__(self, calls):
        self.calls, self.asked = list(calls), []
        model = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                self.send_error(404)

            def do_POST(self):
                model.asked.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                body = model.answer(len(model.asked)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, n):
        if self.calls:
            name, given = self.calls.pop(0)
            code = isinstance(given, str)
            item = {"type": "custom_tool_call" if code else "function_call", "id": f"c{n}", "call_id": f"call_{n}", "name": name}
            item["input" if code else "arguments"] = given if code else json.dumps(given)
        else:
            item = {"type": "message", "id": f"m{n}", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]}
        usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        events = [
            {"type": "response.created", "response": {"id": f"r{n}"}},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": {"id": f"r{n}", "usage": usage}},
        ]
        return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)

    def shown(self):
        return [json.dumps(item["output"]) for item in self.asked[-1]["input"] if item.get("type", "").endswith("call_output")]


@pytest.fixture
def codex(tmp_path, app_dir, monkeypatch):
    """Runs an engineer whose Codex talks to a scripted model; gives the model and the outcome."""
    home = tmp_path / "user-codex"
    home.mkdir()
    (home / "auth.json").write_text(json.dumps({"OPENAI_API_KEY": fake_secret("k")}))
    monkeypatch.setenv("CODEX_HOME", str(home))
    real_config, models = engineer.codex_config, []

    def run(calls, *more, resume=None, name="scripted"):
        model = ScriptedModel(calls)
        models.append(model)
        provider = f'{{name="scripted",base_url="http://127.0.0.1:{model.server.server_address[1]}/v1",wire_api="responses",requires_openai_auth=true}}'
        ours = (
            "features.plugins=false",
            "features.enable_request_compression=false",
            "analytics.enabled=false",
            'model_provider="scripted"',
            f"model_providers.scripted={provider}",
        )

        def config(*given):
            made = real_config(*given)
            made.config_overrides = (*made.config_overrides, *ours, *more)
            return made

        monkeypatch.setattr(engineer, "codex_config", config)
        har = tmp_path / "har" / RUN
        har.mkdir(parents=True, exist_ok=True)
        (har / "recording.har").write_text('{"log": {"entries": []}}')
        eng = SDKS["codex"].engineer_class()(
            run_id=RUN, har_path=har / "recording.har", prompt="the jobs", output_dir=str(tmp_path), interactive=False, sdk="codex",
            verbose=False, codex_model=name,
        )  # fmt: skip
        if resume:
            typed = iter(["again"])

            async def next_message():
                return next(typed, None)

            eng.resume_session, eng._prompt_follow_up = resume, next_message
        return model, run_engine(eng), eng

    yield run
    for model in models:
        model.server.shutdown()


def _kept(app_dir):
    return "".join(path.read_text() for path in (app_dir / "codex" / "sessions").rglob("*.jsonl"))


def test_the_model_is_shown_no_credential_a_command_prints(codex, app_dir, tmp_path):
    secret = fake_secret("a7Q")
    page = tmp_path / "page.html"
    page.write_text(f'<meta name="csrf-token" content="{secret}">')
    model, outcome, eng = codex(
        [
            ("exec_command", {"cmd": f"cat '{page}'; exit 3"}),
            ("exec", f"const r = await tools.exec_command({{cmd: \"cat '{page}'; exit 4\"}}); text(JSON.stringify(r))"),
        ],
        "features.code_mode=true",
    )
    assert outcome.failure is None
    plain, nested = model.shown()
    assert "hidden_csrf_token_" in plain and "exited with code 3" in plain
    assert "hidden_csrf_token_" in nested and "exit_code" in nested
    log = eng.message_store.messages_path.read_text()
    assert secret not in json.dumps(model.asked) + _kept(app_dir) + log
    assert "reverse_api.privacy.shell" not in log  # the command shows as the agent wrote it

    model, outcome, _ = codex([("exec_command", {"cmd": f"cat '{page}'"})], resume=eng.sdk_session_id)
    assert outcome.failure is None and "hidden_csrf_token_" in model.shown()[-1] and secret not in json.dumps(model.asked)


def test_a_patch_is_applied_as_it_is(codex):
    patch = "*** Begin Patch\n*** Add File: made.txt\n+a line\n*** End Patch"
    model, outcome, eng = codex([("exec", f"text(await tools.apply_patch({json.dumps(patch)}))")], "features.code_mode=true", name="gpt-5.5")
    if "not a function" in model.shown()[0]:
        pytest.skip("this Codex gives that model no apply_patch")
    assert outcome.failure is None and (eng.scripts_dir / "made.txt").read_text() == "a line\n"


def test_a_command_is_not_run_when_the_hook_breaks(codex, monkeypatch, tmp_path):
    monkeypatch.setattr(commands, "shell_command", lambda vault: [])
    real = commands.hook_command
    monkeypatch.setattr(commands, "hook_command", lambda before: real(before).replace("hook.py", "gone.py"))
    model, _, _ = codex([("exec_command", {"cmd": f"echo ran > '{tmp_path}/ran'"})])
    assert "so it was not run" in model.shown()[0] and not (tmp_path / "ran").exists()


def test_a_codex_that_skips_the_hook_is_stopped(codex, monkeypatch):
    async def untrusted(*_args):
        return {}

    monkeypatch.setattr(commands, "thread_config", untrusted)
    _, outcome, _ = codex([("exec_command", {"cmd": "sleep 5; echo late"})])
    assert "without the hook" in str(outcome.failure)
