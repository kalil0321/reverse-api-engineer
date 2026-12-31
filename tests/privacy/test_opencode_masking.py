"""What OpenCode's own tools answer reaches the model with stand-ins: the plugin in OpenCode, and rae's side of it."""

import json
import shutil
import subprocess
import sys
from unittest.mock import MagicMock

import httpx2 as httpx
import pytest

from reverse_api.engines.opencode import masking
from reverse_api.engines.opencode.client import opencode_client
from reverse_api.engines.opencode.settings import OpenCodeSetupError
from reverse_api.privacy.run import RunPrivacy
from tests.fake_opencode import FakeOpenCode
from tests.fake_secrets import fake_secret
from tests.test_opencode_turn import errors, make

PLUGINS = ("GET", "/api/plugin")

# Loads the plugin as OpenCode does, plays the events to its hooks and prints what they became.
PLAY = """
import { readFileSync } from 'node:fs'
const { plugin, options, events } = JSON.parse(readFileSync(0, 'utf8'))
const hooks = {}
const hook = (kind) => ({ hook: (name, run) => { hooks[`${kind}.${name}`] = run } })
const event = { subscribe: async function* () { for (const one of events) if (one.file) yield { data: { info: one } } } }
await (await import(plugin)).default.setup({ options, tool: hook('tool'), session: hook('session'), shell: hook('shell'), event })
class ToolError extends Error { _tag = 'Tool.Error' }
const shown = []
for (const { on, ...one } of events) {
  if (!on) continue
  if (one.error) one.error = new ToolError(one.error)
  await hooks[on](one)
  shown.push(one.error ? { error: one.error.message, tag: one.error._tag, same: one.error instanceof ToolError } : one)
}
await new Promise((done) => setTimeout(done, 100))
console.log(JSON.stringify(shown))
"""


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr("reverse_api.privacy.run._PAUSE", 0.01)
    for folder in ("scripts", "work", "har"):
        (tmp_path / folder).mkdir()
    run = RunPrivacy(tmp_path / "scripts", tmp_path / "work", tmp_path / "har" / "recording.har")
    masking.answer_for(run)
    yield run
    masking.answer_for(None)
    masking._answers.left.clear()
    run.close()


def options():
    config = json.loads(masking.masking_env({})["OPENCODE_CONFIG_CONTENT"])
    return config["plugins"][-1]["options"]


def play(*events, **given):
    if not shutil.which("node"):
        pytest.skip("no Node.js here")
    asked = {"plugin": (masking._PLUGIN / "index.js").as_uri(), "options": {**options(), **given}, "events": events}
    done = subprocess.run(["node", "--input-type=module", "-e", PLAY], input=json.dumps(asked), capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def answered(*content, tool="shell", given=None, **result):
    parts = [{"type": "text", "text": text} if isinstance(text, str) else text for text in content]
    given = given or {"command": "curl -i https://a.example"}
    return {"on": "tool.execute.after", "tool": tool, "status": "completed", "input": given, "result": {"content": parts, **result}}


def test_a_command_answers_with_stand_ins_and_keeps_its_shape(run):
    secret = fake_secret("a7Q")
    said = f"HTTP/1.1 200 OK\nSet-Cookie: sid={secret}; Path=/\n\nthe jobs"
    output = {"exitCode": 7, "truncated": False, "output": said}
    shown = play(answered(said, "Exit code: 7", output=output, metadata={"exit": 7}))[0]["result"]
    assert secret not in json.dumps(shown) and run.vault.fill(shown["content"][0]["text"]) == said
    assert shown["content"][1]["text"] == "Exit code: 7" and shown["metadata"] == {"exit": 7}
    assert shown["output"]["exitCode"] == 7 and run.vault.fill(shown["output"]["output"]) == said


def test_a_picture_stays_beside_masked_text(run):
    secret, picture = fake_secret("a7Q"), {"type": "file", "uri": "data:image/png;base64,iVBORw0KGgo=", "mime": "image/png"}
    shown = play(answered(f"Set-Cookie: sid={secret}", picture, "end", tool="read"))[0]["result"]["content"]
    assert [part["type"] for part in shown] == ["text", "file", "text"] and shown[1] == picture and secret not in json.dumps(shown)


def test_a_tool_that_failed_says_why_without_the_values(run):
    secret = fake_secret("a7Q")
    error = f"could not send\nCookie: sid={secret}"
    shown = play({"on": "tool.execute.after", "tool": "shell", "status": "error", "input": {}, "error": error})[0]
    assert "could not send" in shown["error"] and secret not in shown["error"] and shown["tag"] == "Tool.Error" and shown["same"]


@pytest.mark.parametrize("hook", ["session.context", "session.compaction"])
def test_what_a_background_command_printed_is_masked_in_the_message_that_brings_it(run, hook):
    secret = fake_secret("a7Q")
    background = f'<background-result kind="shell">\nSet-Cookie: sid={secret}\n</background-result>'
    messages = [{"role": "user", "content": [{"type": "text", "text": text}]} for text in ("the jobs", background)]
    shown = play({"on": hook, "messages": messages})[0]["messages"]
    assert shown[0] == messages[0] and secret not in json.dumps(shown) and "hidden_sid_" in shown[1]["content"][0]["text"]


@pytest.mark.parametrize("broken", ["masker", "no run", "no rae", "another key"])
def test_what_rae_could_not_check_is_withheld(run, monkeypatch, broken):
    secret, given = fake_secret("a7Q"), {}
    if broken == "masker":
        monkeypatch.setattr(run.masker, "known", MagicMock(side_effect=OSError("no space left on device")))
    given = {"no rae": {"port": 1}, "another key": {"key": "x"}}.get(broken, {})
    events = [
        answered(secret, output={"output": secret}, metadata={"note": secret}),
        {"on": "tool.execute.after", "tool": "read", "status": "error", "input": {}, "error": secret},
        {"on": "session.context", "messages": [{"role": "user", "content": [{"type": "text", "text": f"<background-result>{secret}"}]}]},
    ]
    if broken == "no run":
        options()
        monkeypatch.setattr(masking._answers, "run", None)
    shown = play(*events, **given)
    assert secret not in json.dumps(shown) and json.dumps(shown).count("could not check this answer") >= 3


def test_commands_do_not_see_how_the_plugin_reaches_rae(run):
    env = {"PATH": "/bin", "OPENCODE_CONFIG_CONTENT": "{}"}
    assert play({"on": "shell.create.before", "env": env})[0]["env"] == {"PATH": "/bin"}


def test_what_opencode_keeps_of_the_commands_is_masked_when_the_run_ends(run, tmp_path):
    secret, folder = fake_secret("a7Q"), tmp_path / "opencode" / "shell" / ("ab" * 20)
    folder.mkdir(parents=True)
    kept, other = folder / f"sh_{'2a' * 12}.out", folder / "notes.txt"
    for file in (kept, other):
        file.write_text(f"1\nSet-Cookie: sid={secret}\n2\n")
    play({"file": str(kept)}, {"file": str(other)})
    assert secret in kept.read_text()  # a command may still be writing in it
    masking.answer_for(None)
    assert secret not in kept.read_text() and kept.read_text().startswith("1\n") and secret in other.read_text()
    assert sorted(folder.iterdir()) == sorted([kept, other])


@pytest.fixture
def kept(run, tmp_path, monkeypatch):
    monkeypatch.setattr("reverse_api.privacy.run._PAUSE", 0.01)
    file = tmp_path / "opencode" / "shell" / ("ab" * 20) / f"sh_{'2a' * 12}.out"
    file.parent.mkdir(parents=True)
    secret = fake_secret("a7Q")
    file.write_text(f"Set-Cookie: sid={secret}\n")
    info = file.stat()
    masking._answers.keep(run, file, [str(info.st_dev), str(info.st_ino)])
    yield file, secret
    masking._answers.left.clear()


def _in_use(monkeypatch, times):
    tries, open_file = [], masking.Path.open

    def refused(self, mode="r", *args, **kwargs):
        if mode == "r+b":
            tries.append(self)
            if len(tries) <= times:
                raise PermissionError("in use")
        return open_file(self, mode, *args, **kwargs)

    monkeypatch.setattr(masking.Path, "open", refused)


def test_a_kept_file_in_use_is_tried_again(kept, monkeypatch):
    file, secret = kept
    _in_use(monkeypatch, 3)
    assert masking.answer_for(None) == [] and secret not in file.read_text()


def test_a_kept_file_that_stays_raw_is_named_and_tried_at_the_next_run(kept, monkeypatch, run):
    file, secret = kept
    with monkeypatch.context() as during:
        _in_use(during, 1_000)
        assert masking.answer_for(None) == [file]
    assert secret in file.read_text() and sorted(p.name for p in file.parent.glob("sh_*")) == [file.name]
    assert masking.answer_for(run) == [] and secret not in file.read_text()


def test_the_user_is_told_which_files_stay_raw(kept, tmp_path, monkeypatch):
    file, said = kept[0], []
    engineer = make(tmp_path, monkeypatch)
    monkeypatch.setattr(engineer.ui.console, "print", lambda *text, **_: said.append(" ".join(map(str, text))))
    _in_use(monkeypatch, 1_000)
    engineer._let_go()
    assert any(str(file) in line and "credentials" in line for line in said)


def test_the_plugin_joins_the_settings_the_server_is_given(run, monkeypatch):
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", json.dumps({"plugins": ["mine"], "share": "disabled"}))
    config = json.loads(masking.masking_env({"A": "b"})["OPENCODE_CONFIG_CONTENT"])
    assert config["share"] == "disabled" and config["plugins"][0] == "mine" and len(config["plugins"]) == 2
    assert masking.masking_env({"A": "b"}) == masking.masking_env({"A": "b"})  # the server serves the next run too
    own = json.loads(masking.masking_env({"OPENCODE_CONFIG_CONTENT": '{"shell": "x"}'})["OPENCODE_CONFIG_CONTENT"])
    assert own["shell"] == "x" and len(own["plugins"]) == 1
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", "[")
    with pytest.raises(OpenCodeSetupError, match="OPENCODE_CONFIG_CONTENT"):
        masking.masking_env({})


def listed(*plugins):
    return {PLUGINS: httpx.Response(200, json={"data": list(plugins)})}


@pytest.mark.parametrize(("plugins", "said"), [
    ([{"id": "rae.masking", "source": {"type": "local"}, "state": {"status": "active"}}], None),
    ([{"id": "opencode.git", "source": {"type": "builtin"}, "state": {"status": "active"}}], "your settings may refuse plugins"),
    ([], "still loading"),
    ([{"source": {"type": "local", "path": str(masking._PLUGIN)}, "state": {"status": "failed", "error": "boom"}}], "boom"),
])  # fmt: skip
async def test_a_server_without_the_plugin_is_refused(monkeypatch, plugins, said):
    monkeypatch.setattr(masking, "_LOAD_WAIT", 0)
    monkeypatch.setattr(masking, "_LATE", 0)
    FakeOpenCode(routes=listed(*plugins)).install(monkeypatch)
    async with opencode_client("http://127.0.0.1:4096", 5) as client:
        if said is None:
            return await masking.check_masking(client, {})
        with pytest.raises(OpenCodeSetupError, match=said):
            await masking.check_masking(client, {})


async def test_a_server_that_loads_its_plugins_slowly_is_waited_for(monkeypatch):
    answers = [[], [], [{"id": "rae.masking", "source": {"type": "local"}, "state": {"status": "active"}}]]
    monkeypatch.setattr(masking, "_LATE", 0)
    FakeOpenCode(routes={PLUGINS: lambda _request: httpx.Response(200, json={"data": answers.pop(0)})}).install(monkeypatch)
    async with opencode_client("http://127.0.0.1:4096", 5) as client:
        await masking.check_masking(client, {})
    assert not answers


@pytest.mark.parametrize("ours", [True, False])
async def test_a_run_goes_on_only_where_it_said_what_the_model_sees(tmp_path, monkeypatch, run, ours):
    monkeypatch.setattr(masking, "_LOAD_WAIT", 0)
    monkeypatch.setattr("reverse_api.engines.opencode.engineer.manages", lambda url: ours)
    fake = FakeOpenCode(routes=listed()).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    eng.privacy = run
    result = await eng.analyze_and_generate()
    assert masking._answers.run is None
    if ours:
        assert result is None and "--show-credentials" in errors(eng)[0] and "POST /api/session" not in fake.paths()
    else:
        assert result and "own commands read" in eng.opencode_ui.compatibility_warning.call_args_list[0].args[0]
        assert "file reads" in eng.opencode_ui.compatibility_warning.call_args_list[0].args[0]


@pytest.mark.parametrize("replace,large", [(True, False), (False, True), (True, True)])
def test_an_uncheckable_output_is_reported_and_kept_intact(kept, monkeypatch, replace, large):
    path, secret = kept
    if replace:
        other = path.with_suffix(".new")
        other.write_text(f"mine\nSet-Cookie: sid={secret}\n")
        other.replace(path)
    if large:
        monkeypatch.setattr(masking, "_LARGEST", 1)
    before = path.read_bytes()
    assert masking.answer_for(None) == [path]
    assert path.read_bytes() == before


def test_a_retry_does_not_write_a_replacement(kept, monkeypatch, run):
    path, secret = kept
    with monkeypatch.context() as during:
        _in_use(during, 1_000)
        assert masking.answer_for(None) == [path]
    other = path.with_suffix(".new")
    other.write_text(f"mine\nCookie: sid={secret}\n")
    other.replace(path)
    assert masking.answer_for(run) == [path] and secret in path.read_text()


def test_a_new_env_value_is_hidden_in_the_kept_file(kept, run):
    path, _ = kept
    value = fake_secret("a7Q")
    run.vault.env_file.write_text(f"ACME_TOKEN={value}\n")
    with path.open("a") as stream:
        stream.write(f"repeated {value}\n")
    assert masking.answer_for(None) == []
    assert value not in path.read_text() and value in run.vault.fill(path.read_text())


def test_a_rewrite_is_not_a_command_appending_output(kept):
    path, secret = kept
    path.write_text(f"mine\nCookie: sid={secret}\n")
    assert masking.answer_for(None) == [path] and secret in path.read_text()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows prevents replacing the open file")
def test_a_new_file_during_masking_is_untouched(kept, run, monkeypatch):
    path, secret = kept
    mask = run.masker.known

    def swap(text):
        other = path.with_suffix(".new")
        other.write_text(f"mine {secret}")
        other.replace(path)
        return mask(text)

    monkeypatch.setattr(run.masker, "known", swap)
    assert masking.answer_for(None) == [path] and path.read_text() == f"mine {secret}"


@pytest.mark.parametrize("wrong", ["identity", "directory", "missing"])
def test_rae_needs_the_plugins_file_in_the_shell_directory(run, tmp_path, wrong):
    folder = tmp_path / "opencode" / ("shell" if wrong != "directory" else "other") / ("ab" * 20)
    folder.mkdir(parents=True)
    path = folder / f"sh_{'2a' * 12}.out"
    value = fake_secret("a7Q")
    path.write_text(f"Cookie: sid={value}")
    info = path.stat()
    identity = [str(info.st_dev), str(info.st_ino + (wrong == "identity"))]
    masking._answers.keep(run, path, None if wrong == "missing" else identity)
    assert masking.answer_for(None) == [path] and value in path.read_text()
