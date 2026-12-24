"""A sandboxed run on OpenCode: what it may touch, the server it gets, and the shell that holds its commands."""

import asyncio
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import httpx2 as httpx
import pytest

from reverse_api.engines.opencode import sandbox
from reverse_api.engines.opencode.engineer import OpenCodeEngineer
from reverse_api.engines.opencode.sandbox import OpenCodeSandbox
from reverse_api.engines.opencode.settings import OpenCodeSetupError
from tests.fake_opencode import SESSION, FakeOpenCode, event, started, succeeded, tool
from tests.test_opencode_turn import errors, make

pytestmark = pytest.mark.skipif(os.name == "nt", reason="no sandbox on Windows")


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    for folder in ("rae/scripts/r1", "rae/tmp-1", "rae/har/r1", "private"):
        (home / folder).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(sandbox, "get_app_dir", lambda: home / "app")
    monkeypatch.setattr(sandbox, "_node", lambda: shutil.which("node") or "node")
    monkeypatch.setattr(sandbox, "_library", lambda: home / "library.mjs")
    monkeypatch.setattr(OpenCodeSandbox, "_try", lambda self, shell: None)
    return home


@pytest.fixture
def held(home):
    return OpenCodeSandbox("r1", [home / "rae/scripts/r1"], home / "rae/tmp-1", [home / "rae/har/r1"], None, "playwright-r1")


@pytest.mark.parametrize(
    "action,resources,given,allowed",
    [
        ("shell", ["cat ~/.ssh/config"], {"command": "cat ~/.ssh/config"}, True),  # held by the shell
        ("edit", ["client.py"], {"path": "client.py"}, True),
        ("edit", ["{home}/rae/tmp-1/a.py", "../r2/client.py"], {"patchText": "..."}, False),
        ("edit", [], {}, False),
        ("read", ["{home}/rae/har/r1/recording.har"], {"path": "{home}/rae/har/r1/recording.har"}, True),
        ("read", ["{home}/private/note.txt"], {"path": "{home}/private/note.txt"}, False),
        ("read", ["client.py"], {"path": "~/private/note.txt"}, False),
        ("read", ["client.py"], None, False),
        ("glob", ["**/*.txt"], {"pattern": "**/*.txt", "path": "{home}"}, False),
        ("glob", ["{home}/private/*"], {"pattern": "{home}/private/*"}, False),
        ("grep", ["key"], {"pattern": "key", "path": "/"}, False),
        ("grep", ["key"], {"pattern": "key"}, True),
        ("webfetch", ["https://example.com"], {"url": "https://example.com"}, False),
        ("playwright-r1_browser_click", ["*"], {"element": "Next"}, True),
        ("playwright-r1_browser_navigate", ["*"], {"url": "http://127.0.0.1:4096/"}, False),
        ("playwright-r1_browser_navigate", ["*"], {"url": "file:///etc/hosts"}, False),
        ("playwright-r1_browser_run_code", ["*"], {"code": "1"}, False),
        ("other_tool", ["*"], {}, False),
    ],
)  # fmt: skip
def test_what_a_tool_may_do(held, home, action, resources, given, allowed):
    def here(value):
        return value.replace("{home}", str(home)) if isinstance(value, str) else value

    given = {key: here(value) for key, value in given.items()} if given is not None else None
    refused = asyncio.run(held.refusal(action, [here(resource) for resource in resources], given))
    assert (refused is None) is allowed, refused


def test_a_long_answer_can_be_read_where_opencode_saved_it(held, home, monkeypatch):
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    data = home / ".local/share/opencode"
    kept = [str(data / "tool-output/tool_2a99c7d5d001RWQRE7aY6vMQgv"), str(data / f"shell/{'9f' * 20}/sh_2a9aba06b001Sg4GdK3dk6Hd52.out")]
    others = [str(data / "auth.json"), str(data / "shell"), str(home / "private/note.txt")]
    text = f"1\n2\nfull output saved to {' '.join([kept[1], *others])}"
    held.saved({"content": [{"type": "text", "text": text}], "metadata": {"outputPath": kept[0]}})
    for path in kept:
        assert asyncio.run(held.refusal("read", [path], {"path": path})) is None
    for path in others:
        assert asyncio.run(held.refusal("read", [path], {"path": path}))


def test_the_server_goes_by_raes_settings_alone(held, home, monkeypatch):
    monkeypatch.setenv("SHOP_API_TOKEN", "made-up")
    env = held.server_env({"ollama": {}})
    config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    settings = json.loads((held.folder / "settings.json").read_text(encoding="utf-8"))
    assert config["providers"] == {"ollama": {}} and config["policies"][0]["effect"] == "deny"
    assert "SHOP_API_TOKEN" in settings["hidden"] and "SHOP_API_TOKEN" not in env
    assert str(home) in settings["sandbox"]["filesystem"]["denyRead"]
    assert Path(settings["env"]["CLAUDE_CODE_TMPDIR"]).is_dir()
    assert not any(held.folder.resolve().is_relative_to(folder) for folder in held.writable)
    ours = {"type": "document", "info": {"shell": config["shell"], "policies": config["policies"]}}
    held.check([{"type": "directory", "path": "/x"}, ours])
    for loaded in ([], [ours, {"type": "document", "info": {"shell": "/bin/zsh"}}], [{"type": "document", "info": {"shell": config["shell"]}}], None):
        with pytest.raises(OpenCodeSetupError, match="rae's settings alone"):
            held.check(loaded)


LIBRARY = """
import { appendFileSync } from 'node:fs'
let ask
export const SandboxManager = {
  async initialize(config, callback) { if (process.env.BROKEN) throw new Error('no sandbox here'); ask = callback },
  async wrapWithSandbox(command) {
    if (process.env.UNHELD) return command
    const hosts = {}
    for (const host of ['127.0.0.1', '[::1]', '[::ffff:10.0.0.8]', 'localhost', '93.184.216.34']) hosts[host] = await ask({ host })
    appendFileSync(process.env.SEEN, JSON.stringify(hosts))
    return 'echo held; ' + command
  },
}
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
def test_the_shell_holds_each_command_or_does_not_run_it(held, home, monkeypatch):
    (home / "library.mjs").write_text(LIBRARY, encoding="utf-8")
    monkeypatch.setenv("SHOP_API_TOKEN", "made-up")
    shell = json.loads(held.server_env()["OPENCODE_CONFIG_CONTENT"])["shell"]

    def run(*args, **env):
        given = {**os.environ, "OPENCODE_CONFIG_CONTENT": "x", "SEEN": str(home / "seen"), **env}
        return subprocess.run([shell, *args], env=given, capture_output=True, text=True, timeout=30, check=False)

    done = run("-c", 'echo "[$SHOP_API_TOKEN$OPENCODE_CONFIG_CONTENT] $NODE_USE_ENV_PROXY"; exit 3')
    assert (done.stdout, done.returncode) == ("held\n[] 1\n", 3), done.stderr
    hosts = json.loads((home / "seen").read_text(encoding="utf-8"))
    assert [host for host, public in hosts.items() if public] == ["93.184.216.34"]
    for args, env, said in (
        (["-c", "echo ran"], {"BROKEN": "1"}, "no sandbox here"),
        (["-c", "echo ran"], {"UNHELD": "1"}, "not be held"),
        (["-l"], {}, "only takes"),
    ):
        done = run(*args, **env)
        assert done.returncode == 126 and done.stdout == "" and said in done.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
def test_a_machine_that_cannot_hold_a_command_is_told_of_first(held, home, monkeypatch):
    shell = Path(json.loads(held.server_env()["OPENCODE_CONFIG_CONTENT"])["shell"])
    monkeypatch.undo()
    monkeypatch.setenv("SEEN", str(home / "seen"))
    (home / "library.mjs").write_text(LIBRARY, encoding="utf-8")
    held._try(shell)
    monkeypatch.setenv("BROKEN", "1")
    with pytest.raises(OpenCodeSetupError, match="no sandbox here"):
        held._try(shell)
    held.end()
    assert not held.folder.exists()


@pytest.mark.parametrize("said,able", [("v22.12.0", True), ("v26.7.0", True), ("v22.11.0", False), ("", False)])
def test_node_must_be_recent_enough(monkeypatch, said, able):
    monkeypatch.setattr(sandbox, "trusted_which", lambda name: "/usr/bin/node")
    with patch.object(sandbox.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=said)):
        if able:
            assert sandbox._node() == "/usr/bin/node"
        else:
            with pytest.raises(OpenCodeSetupError, match="22.12"):
                sandbox._node()


def test_two_runs_at_once_install_the_library_once(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from reverse_api.system import node

    def npm(command, **_):
        installs.append(command)
        time.sleep(0.3)
        package = Path(command[command.index("--prefix") + 1]) / "node_modules" / "tool"
        package.mkdir(parents=True)
        (package / "package.json").write_text('{"name": "tool", "version": "1.0.0", "bin": "cli.js"}')
        (package / "cli.js").write_text("")
        return subprocess.CompletedProcess(command, 0)

    installs = []
    with (
        patch.object(node, "trusted_which", return_value="/usr/bin/x"),
        patch.object(node.subprocess, "run", side_effect=npm),
        ThreadPoolExecutor(2) as pool,
    ):
        assert list(pool.map(lambda _: node.install("tool@1.0.0", tmp_path / "copy", wait=True), range(2))) == [True, True]
    assert len(installs) == 1


def test_the_run_stops_when_the_library_cannot_be_installed(monkeypatch):
    monkeypatch.setattr(sandbox, "installed_entry", lambda spec: None)
    monkeypatch.setattr(sandbox, "install", lambda spec, wait: False)
    with pytest.raises(OpenCodeSetupError, match="could not install"):
        sandbox._library()


def run_held(tmp_path, monkeypatch, turn, config=None):
    """A sandboxed turn against the server in memory, which stands for the one rae starts."""
    asked = {}

    def loaded(request):
        document = {"type": "document", "info": json.loads(asked["env_overrides"]["OPENCODE_CONFIG_CONTENT"])}
        return httpx.Response(200, json=config if config is not None else [document])  # without the usual envelope

    fake = FakeOpenCode(turn=turn, routes={("GET", "/api/config"): loaded})
    fake.install(monkeypatch)
    eng = make(tmp_path, monkeypatch, OpenCodeEngineer)
    eng.sandboxed = True
    from reverse_api.engines.opencode import engineer as module

    ensure = module.ensure_opencode_server

    async def ensured(client, **given):
        asked.update(given)
        return await ensure(client, base_url=given["base_url"], env_overrides=None)

    monkeypatch.setattr(module, "ensure_opencode_server", ensured)
    return asyncio.run(asyncio.wait_for(eng.analyze_and_generate(), 10)), eng, fake, asked


def test_a_turn_refuses_what_is_outside_the_run(tmp_path, home, monkeypatch):
    def asks(call, name, given, resource):
        return [
            *tool(call, name, given)[:-1],
            event("permission.asked", sessionID=SESSION, id=f"per_{call}", action=name, resources=[resource], source={"id": call}),
        ]

    stops = []

    async def removed(self):
        self.mcp_name = None

    monkeypatch.setattr(OpenCodeEngineer, "_get_opencode_mcp_config", lambda self: setattr(self, "mcp_name", "playwright-r1"))
    monkeypatch.setattr(OpenCodeEngineer, "_remove_browser", removed)
    monkeypatch.setattr(OpenCodeEngineer, "_let_go", lambda self: stops.append("too early" if self.mcp_name else "with the browser gone"))
    private = str(home / "private/note.txt")
    turn = [started(), *asks("c1", "read", {"path": private}, private), *asks("c2", "shell", {"command": "ls"}, "ls"), succeeded()]
    result, eng, fake, asked = run_held(tmp_path, monkeypatch, turn)
    assert result is not None, errors(eng)
    refused, granted = (fake.sent("POST", f"/api/session/{SESSION}/permission/per_{call}/reply")[0] for call in ("c1", "c2"))
    assert refused["decision"] == "reject" and private in refused["message"] and granted == {"decision": "once"}
    assert stops == ["with the browser gone"], "the browser server is removed through it"
    assert asked["own"] is True and asked["base_url"] != "http://127.0.0.1:4096"


def test_a_server_with_other_settings_gets_no_prompt(tmp_path, home, monkeypatch):
    result, eng, fake, _ = run_held(tmp_path, monkeypatch, [started(), succeeded()], config=[])
    assert result is None and "rae's settings alone" in " ".join(errors(eng))
    assert not fake.sent("POST", f"/api/session/{SESSION}/prompt")


def test_a_run_of_its_own_never_joins_a_server_already_there(monkeypatch):
    from reverse_api.engines.opencode import server

    seen = []
    monkeypatch.setattr(server, "_start_managed_server", lambda url, env: seen.append(url) or (None, "p", False))

    async def go():
        async with httpx.AsyncClient(transport=FakeOpenCode().transport) as client:
            await server.ensure_opencode_server(client, base_url="http://127.0.0.1:4096", env_overrides={}, own=True)

    with pytest.raises(OpenCodeSetupError, match="of its own"):
        asyncio.run(go())
    assert seen
