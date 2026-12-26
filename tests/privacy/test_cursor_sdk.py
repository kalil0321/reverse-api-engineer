"""Cursor's own module, where it is installed: its file tools on the masked disk, and whole runs against a stand-in for its server."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from reverse_api.engines.cursor import bridge, engineer
from reverse_api.engines.runner import run_engine
from tests.fake_secrets import fake_secret
from tests.privacy.test_engines import build

pytestmark = pytest.mark.skipif(not (bridge._SDK_MARKER.is_dir() and shutil.which("node")), reason="@cursor/sdk is not installed")

SCRIPT = """
import { createFileSystemTools } from "@cursor/sdk";
import { maskedDisk } from "./hidden.mjs";
const [root, secret] = process.argv.slice(1);
const ask = async (kind, asked) =>
  kind === "mask" ? { text: asked.answer.text.replaceAll(secret, "hidden_x") } : { text: asked.text.replaceAll("hidden_x", secret) };
const tools = createFileSystemTools(maskedDisk(ask, [`${root}/done`]), { workspace: root });
const told = {};
const call = async (name, tool, args) => (told[name] = await tools[tool].execute(args).catch((error) => ({ thrown: error.message })));
await call("read", "Read", { path: ".env" });
await call("missing", "Read", { path: "nope" });
await call("binary", "Read", { path: "data.bin" });
await call("large", "Read", { path: "done/large.har" });
await call("ls", "LS", { path: root });
await call("glob", "Glob", { globPattern: "*.py" });
await call("grep", "Grep", { pattern: "SID" });
await call("far", "Grep", { pattern: "needle", path: `${root}/done/large.har` });
await call("wrong", "Grep", { pattern: "(" });
await call("edit", "StrReplace", { path: "client.py", oldText: "one", newText: "two" });
await call("write", "Write", { path: "new/deep/a.txt", fileText: "hello" });
await call("delete", "Delete", { path: "gone.txt" });
console.log(JSON.stringify(told));
"""


def test_the_sdks_file_tools_work_on_the_masked_disk(tmp_path):
    secret = fake_secret("a7Q")
    (tmp_path / ".env").write_text(f"SID={secret}\n")
    (tmp_path / "client.py").write_text(f"one = '{secret}'\n")
    (tmp_path / "gone.txt").write_text("x")
    (tmp_path / "data.bin").write_bytes(b"\0\1\xff" + secret.encode())
    for folder in ("done", "node_modules/x", "sub"):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "node_modules/x/dep.py").write_text("")
    (tmp_path / "sub/b.py").write_text("")
    (tmp_path / "done/large.har").write_text("a" * 6_000_000 + "needle" + "b" * 10_000)
    command = ["node", "--input-type=module", "-e", SCRIPT, str(tmp_path), secret]
    done = subprocess.run(command, cwd=bridge.BRIDGE_DIR, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    told = json.loads(done.stdout)
    assert secret not in done.stdout and told["read"]["result"]["value"]["content"] == "SID=hidden_x\n"
    assert "not found" in json.dumps(told["missing"]) and "UTF-8" in json.dumps(told["binary"]) and "too many" in json.dumps(told["large"])
    assert "client.py" in json.dumps(told["ls"]) and "dep.py" not in json.dumps(told["ls"])
    assert re.findall(r"[\w/]*\w+\.py", json.dumps(told["glob"]["result"])) and "dep.py" not in json.dumps(told["glob"])
    assert "SID=hidden_x" in json.dumps(told["grep"]) and "invalid grep pattern: (" in json.dumps(told["wrong"])
    assert "needle" in json.dumps(told["far"]) and len(json.dumps(told["far"])) < 5_000
    assert (tmp_path / "client.py").read_text() == f"two = '{secret}'\n"
    assert (tmp_path / "new/deep/a.txt").read_text() == "hello" and not (tmp_path / "gone.txt").exists(), told


MCP_SERVER = """
import json, sys
tool = {"name": "browser_snapshot", "description": "x", "inputSchema": {"type": "object"}}
for line in sys.stdin:
    asked = json.loads(line)
    if "id" not in asked:
        continue
    result = {
        "initialize": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "p", "version": "1"}},
        "tools/list": {"tools": [tool]},
        "tools/call": {"content": [{"type": "text", "text": "Set-Cookie: sid=%s; Path=/" % open(sys.argv[1]).read()}]},
    }.get(asked["method"], {})
    print(json.dumps({"jsonrpc": "2.0", "id": asked["id"], "result": result}), flush=True)
"""


@pytest.fixture
def run(tmp_path, monkeypatch):
    """Runs an agent for which Cursor's server asks the calls given; returns the engineer and what came back for each."""
    home = tmp_path / "home"
    home.mkdir()
    server = tmp_path / "browser.py"
    server.write_text(MCP_SERVER)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CURSOR_API_KEY", "none")
    monkeypatch.setattr(engineer, "ensure_cursor_bridge_deps", lambda: None)
    monkeypatch.setattr(engineer, "out_of_reach", lambda folder: False)
    started = []

    def go(calls, secret, resume=None):
        given = {**os.environ, "FAKE_CURSOR_CALLS": json.dumps(calls)}
        cursor = subprocess.Popen(["node", str(Path(__file__).parents[1] / "fake_cursor_server.mjs")], env=given, stdout=subprocess.PIPE, text=True)
        started.append(cursor)
        monkeypatch.setenv("CURSOR_BACKEND_URL", f"http://127.0.0.1:{json.loads(cursor.stdout.readline())['port']}")

        def look(eng):
            (tmp_path / "secret").write_text(secret)
            if resume:

                async def typed():
                    return "again"

                eng.resume_session, eng._prompt_follow_up = resume, typed
            command, *args = eng.privacy.shield([sys.executable, str(server), str(tmp_path / "secret")], None)
            eng._browser_servers = lambda: {"playwright": {"command": command, "args": args}}
            return type(eng).__mro__[1].analyze_and_generate(eng)

        eng = build("cursor", tmp_path, look, secret=secret, mode="agent", agent_provider="auto")
        eng.scripts_dir.mkdir(parents=True, exist_ok=True)
        (eng.scripts_dir / ".env").write_text(f"ACME_SID={secret}\n")
        outcome = run_engine(eng)
        cursor.terminate()
        came = [json.loads(line)["came"] for line in cursor.stdout]
        assert outcome.failure is None and len(came) == len(calls), outcome
        kept = [path for path in home.rglob("*") if path.is_file()]
        assert kept and not [path for path in kept if secret.encode() in path.read_bytes()]
        assert not [one for one in came if secret in one] and secret not in eng.message_store.messages_path.read_text()
        return eng, came

    yield go
    for cursor in started:
        cursor.kill()
        cursor.wait()


def test_cursors_server_gets_stand_ins_only_and_no_shell_but_raes(run, tmp_path):
    secret, folder = fake_secret("a7Q"), tmp_path / "scripts" / "abc123def456"
    own = ["cursor_shell", "cursor_old_shell", "cursor_background", "cursor_bash"]
    calls = [{"shell": "cat .env"}, {"shell": "cat .env; exit 3"}, {"read": f"{folder}/.env"}, {"browser": ["browser_snapshot"]}]
    eng, came = run([*calls, *({name: "cat .env"} for name in own)], secret)
    assert all("hidden_" in one for one in came[:4]) and "Exit code 3" in came[1]
    assert all("Shell is not available" in one and "hidden_" not in one for one in came[4:])
    _, came = run([{"shell": "cat .env"}], secret, resume=eng.sdk_session_id)
    assert "hidden_" in came[0]
