"""A run on the Cursor SDK that hides the credentials: the real bridge in Node, with a stand-in for Cursor's own module."""

import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from reverse_api.engines.cursor import bridge, engineer
from reverse_api.engines.cursor.hidden import out_of_reach
from reverse_api.engines.runner import run_engine
from reverse_api.privacy import run as privacy
from reverse_api.runs import context
from reverse_api.runs.files import working
from reverse_api.runs.records import session_recorder
from tests.fake_secrets import fake_secret
from tests.privacy.test_engines import RUN, build
from tests.test_purge_command import purge

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("node") or bridge._cursor_node_version_error() is not None, reason="needs Node 22.13 and bash"
)
MCP_SERVER = """
import json, sys
for line in sys.stdin:
    asked = json.loads(line)
    failed = asked["params"]["name"].startswith("broken")
    content = [{"type": "text", "text": "Set-Cookie: sid=%s; Path=/" % open(sys.argv[1]).read()}]
    print(json.dumps({"jsonrpc": "2.0", "id": asked["id"], "result": {"content": content, "isError": failed}}), flush=True)
"""


@pytest.fixture
def cursor(tmp_path, monkeypatch):
    """Runs an engineer whose agent does the steps given, and returns it with what its model saw and what was kept."""
    folder, store = tmp_path / "bridge", tmp_path / "cursor-store.jsonl"
    sdk = folder / "node_modules" / "@cursor" / "sdk"
    sdk.mkdir(parents=True)
    for name in ("run.mjs", "hidden.mjs"):
        shutil.copy(bridge.BRIDGE_DIR / name, folder / name)
    shutil.copy(Path(__file__).parents[1] / "fake_cursor_sdk.mjs", sdk / "index.mjs")
    (sdk / "package.json").write_text('{"name": "@cursor/sdk", "type": "module", "exports": "./index.mjs"}')
    monkeypatch.setattr(engineer, "BRIDGE_DIR", folder)
    monkeypatch.setattr(engineer, "BRIDGE_SCRIPT", folder / "run.mjs")
    monkeypatch.setattr(engineer, "ensure_cursor_bridge_deps", lambda: None)
    monkeypatch.setattr(engineer, "out_of_reach", lambda folder: False)  # Linux has the tests' folders in /tmp
    monkeypatch.setenv("CURSOR_API_KEY", "none")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("FAKE_CURSOR_STORE", str(store))

    def run(steps, *, secret, before=lambda eng: None, **options):
        def look(eng):
            before(eng)
            monkeypatch.setenv("FAKE_CURSOR", json.dumps([step(eng) if callable(step) else step for step in steps]))
            return type(eng).__mro__[1].analyze_and_generate(eng)

        store.unlink(missing_ok=True)
        eng = build("cursor", tmp_path, look, secret=secret, **options)
        outcome = run_engine(eng)
        kept = [json.loads(line) for line in store.read_text().splitlines()]
        log = eng.message_store.messages_path.read_text()
        assert secret not in store.read_text() and secret not in log, "a real value got out"
        return eng, outcome, kept, [one["saw"] for one in kept if "saw" in one], log

    return run


def text(answer):
    return answer["content"][0]["text"]


def write_env(eng, secret):
    eng.scripts_dir.mkdir(parents=True, exist_ok=True)
    (eng.scripts_dir / ".env").write_text(f"ACME_SID={secret}\n")


def env(eng):
    return str(eng.scripts_dir / ".env")


def test_commands_files_and_searches_show_no_credential(cursor):
    secret = fake_secret("a7Q")
    steps = [
        {"shell": "cat .env; echo fine >&2"},
        {"shell": "cat .env; exit 3"},
        lambda eng: {"read": env(eng)},
        lambda eng: {"grep": "nothing like it", "path": str(eng.scripts_dir)},
        lambda eng: {"grep": "hidden_", "path": env(eng)},
        lambda eng: {"read": str(eng._shown_har)},
        lambda eng: {"list": True, "path": str(eng.scripts_dir)},
        {"shell": "echo ${CURSOR_API_KEY:-no key}"},
    ]
    eng, outcome, kept, saw, log = cursor(steps, secret=secret, before=lambda eng: write_env(eng, secret))
    assert outcome.failure is None and eng.masks_commands
    ran, failed, read, nothing, found, har, listed, key = saw
    assert "hidden_" in text(ran) and "fine" in text(ran) and not ran["isError"]
    assert "hidden_" in text(failed) and "Exit code 3" in text(failed) and failed["isError"]
    assert read.startswith("ACME_SID=hidden_") and nothing == [] and found[0]["line"] == read.strip() and "hidden_" in har
    assert [one["path"] for one in listed] == [env(eng)] and text(key).strip() == "no key"
    assert kept[1]["workspace"] == str(eng.scripts_dir) == kept[1]["cwd"] and kept[1]["settings"] == []
    assert "custom-user-tools" in kept[1]["prompt"] and str(eng.har_path) not in kept[1]["prompt"]
    assert '"shell"' in log and "cat .env" in log


def test_an_edited_file_keeps_its_values_and_the_env_file_gets_them(cursor, tmp_path):
    secret, old = fake_secret("a7Q"), fake_secret("b8R")
    client, hidden = tmp_path / "client.py", {}
    client.write_text(f'HEADERS = {{"Cookie": "sid={old}"}}\n')

    def before(eng):
        hidden.update(old=eng.privacy.vault.hide(old, "sid"), new=eng.privacy.vault.hide(secret, "sid"))

    steps = [
        {"read": str(client)},
        lambda eng: {"write": str(client), "text": f'# mine {hidden["new"]}\nHEADERS = {{"Cookie": "sid={hidden["old"]}"}}\n'},
        lambda eng: {"write": env(eng), "text": f"SID={hidden['new']}\n"},
    ]
    eng, _, _, saw, _ = cursor(steps, secret=secret, before=before)
    assert old not in saw[0] and hidden["old"] in saw[0]
    assert client.read_text() == f'# mine {hidden["new"]}\nHEADERS = {{"Cookie": "sid={old}"}}\n'
    assert Path(env(eng)).read_text() == f"SID={secret}\n"


def test_nothing_is_shown_nor_written_when_rae_cannot_check(cursor, tmp_path):
    secret, hidden = fake_secret("a7Q"), {}
    note = tmp_path / "note.txt"
    note.write_text(f"sid={secret}")

    def before(eng):
        def broken(*_):
            raise OSError("no space left on device")

        hidden["sid"] = eng.privacy.vault.hide(secret, "sid")
        eng.privacy.filler.stop()
        eng.privacy.filler.fill = lambda: True
        eng.privacy.masker.known = eng.privacy.masker.text = eng.privacy.vault.fill = broken

    steps = [{"shell": f"cat {note}"}, {"shell": f"cat {note}; false"}, {"read": str(note)}, {"grep": "sid", "path": str(note)}]
    steps.append(lambda eng: {"write": str(note), "text": hidden["sid"]})
    *shown, searched, written = cursor(steps, secret=secret, before=before)[3]
    assert all("could not check" in json.dumps(one) for one in shown) and searched == []
    assert "could not check" in written and note.read_text() == f"sid={secret}"


@pytest.mark.parametrize("tool", ["browser_snapshot", "broken_snapshot"])
def test_the_browser_answers_through_the_shield(cursor, tmp_path, tool):
    secret, server = fake_secret("a7Q"), tmp_path / "server.py"
    server.write_text(MCP_SERVER)
    (tmp_path / "secret").write_text(secret)

    def before(eng):
        command, *args = eng.privacy.shield([sys.executable, str(server), str(tmp_path / "secret")], None)
        eng._browser_servers = lambda: {"playwright": {"command": command, "args": args}}

    _, outcome, _, (saw,), log = cursor([{"mcp": tool}], secret=secret, before=before, mode="agent", agent_provider="auto")
    assert outcome.failure is None and text(saw).startswith("Set-Cookie: sid=hidden_") and f"mcp__playwright__{tool}" in log


def test_a_follow_up_and_a_reopened_agent_hide_them_too(cursor):
    secret, typed = fake_secret("a7Q"), iter(["again", None, "once more", None])

    def before(eng):
        async def follow_up():
            return next(typed)

        eng.interactive, eng._prompt_follow_up = True, follow_up
        write_env(eng, secret)

    def reopened(eng):
        before(eng)
        eng.resume_session, eng.in_run_folder = "agent-0", False

    _, _, kept, saw, _ = cursor([{"shell": "cat .env"}], secret=secret, before=before)
    assert [one for one in kept if "saw" not in one and "prompt" not in one] == [{"made": "agent-1"}, {"reopened": "agent-1"}]
    assert len(saw) == 2 and all("hidden_" in text(one) for one in saw)

    step = {"shell": "cat .env", "args": {"working_directory": f"scripts/{RUN}"}}
    eng, _, kept, saw, _ = cursor([step], secret=secret, before=reopened)
    assert kept[0] == {"reopened": "agent-0"} and kept[1]["cwd"] == str(eng.scripts_dir.parent.parent)
    assert kept[1]["prompt"].startswith("once more") and "custom-user-tools" in kept[1]["prompt"] and "hidden_" in text(saw[0])


def test_a_long_command_is_stopped_and_what_it_left_running_too(cursor):
    steps = [
        {"shell": "echo before; sleep 60", "args": {"timeout_seconds": 3}},
        {"shell": "sleep 300 & echo $!"},
        {"shell": "yes hidden | head -c 3000000"},
    ]
    late, left, much = map(text, cursor(steps, secret=fake_secret("a7Q"))[3])
    assert late.startswith("before\nStopped after 3 seconds")
    assert len(much) < 31_000 and "left out" in much
    with pytest.raises(ProcessLookupError):
        os.kill(int(left), 0)


def test_a_run_that_shows_them_keeps_cursors_own_tools(cursor):
    privacy.choose(True)
    try:
        _, outcome, kept, _, _ = cursor([], secret=fake_secret("a7Q"))
    finally:
        privacy.choose(False)
    assert outcome.failure is None and "workspace" not in kept[1] and "custom-user-tools" not in kept[1]["prompt"]


def test_what_a_purge_of_the_run_leaves_holds_no_credential(cursor, tmp_path):
    secret = fake_secret("a7Q")
    context.session_manager.add_run(RUN, "the jobs", sdk="cursor", paths={"har_dir": str(tmp_path / "har" / RUN)})

    def before(eng):
        eng.on_session = session_recorder(RUN, "engineer", "cursor", None, str(tmp_path))

    with working(RUN):
        cursor([{"shell": f"cat {tmp_path}/har/{RUN}/recording.har"}], secret=secret, before=before)
    assert context.session_manager.get_run(RUN)["sdk_session"]["id"]
    said = purge(RUN, "-o", str(tmp_path), "--yes", "--json")
    assert said["folders"] == [str(tmp_path.resolve())] and said["runs"] == [RUN] and said["conversation_copies"] == ["cursor"]
    assert not (tmp_path / "har" / RUN).exists() and not (tmp_path / "messages" / f"{RUN}.jsonl").exists()
    left = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert tmp_path / "cursor-store.jsonl" in left and not [path for path in left if secret.encode() in path.read_bytes()]


def test_folders_under_tmp_keep_cursors_own_tools():
    assert out_of_reach(Path("/tmp/x")) and not out_of_reach(Path("/private/tmp/x"))
