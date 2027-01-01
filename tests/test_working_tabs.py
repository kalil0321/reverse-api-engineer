"""The relay between chrome-devtools-mcp and the user's Chrome, and what it shows on the tabs rae works in."""

import asyncio
import json
import re
import shutil
import subprocess
from contextlib import asynccontextmanager
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web

from reverse_api.browser import relay as relay_module
from reverse_api.browser import working_tab as working_tab_module
from reverse_api.browser.relay import Relay
from reverse_api.browser.working_tab import EXTENSION, LABEL

START = Relay.start
BROWSER, WORKER = "rae-browser", "session-of-worker"


@pytest.fixture(autouse=True)
def real_relay(app_dir, monkeypatch):
    monkeypatch.setattr(Relay, "start", START)


class FakeChrome:
    """Answers like Chrome what the relay relies on, and notes every command."""

    def __init__(self, *, extensions=True, status=0):
        self.extensions, self.status = extensions, status
        self.asked, self.pages, self.connections = [], {}, 0
        self.worker = False
        self.dead_worker = False
        self.silent, self.silent_sessions = set(), {"session-of-dead"}
        self.runs = 0
        self.allowed = asyncio.Event()
        self.allowed.set()

    def methods(self, session=...):
        return [m["method"] for m in self.asked if session is ... or m.get("sessionId") == session]

    def scripts(self):
        return [m["params"]["expression"] for m in self.asked if m["method"] == "Runtime.evaluate"]

    async def handle(self, request):
        self.connections += 1
        await self.allowed.wait()
        if self.status:
            return web.Response(status=self.status)
        self.socket = web.WebSocketResponse()
        await self.socket.prepare(request)
        async for received in self.socket:
            message = json.loads(received.data)
            self.asked.append(message)
            if message["method"] in self.silent or message.get("sessionId") in self.silent_sessions:
                continue
            reply = {"id": message["id"], **self.answer(message["method"], message.get("params") or {})}
            await self.socket.send_json(reply | ({"sessionId": message["sessionId"]} if "sessionId" in message else {}))
        return self.socket

    async def event(self, method, params, session=None):
        await self.socket.send_json({"method": method, "params": params} | ({"sessionId": session} if session else {}))

    def answer(self, method, params):
        if method.startswith("Extensions.") and not self.extensions:
            return {"error": {"message": "Method not available."}}
        return {"result": getattr(self, method.replace(".", "_"), lambda params: {})(params)}

    def Target_attachToBrowserTarget(self, params):
        return {"sessionId": BROWSER}

    def Target_attachToTarget(self, params):
        return {"sessionId": f"session-of-{params['targetId']}"}

    def Target_createTarget(self, params):
        return {"targetId": self.add_page(params["url"])}

    def Target_getTargets(self, params):
        worker = {"type": "service_worker", "targetId": "worker", "url": "chrome-extension://abc/rae-tabs.js"}
        pages = [{"type": "page", "targetId": target, "url": url} for target, url in self.pages.items()]
        wanted = params["filter"][0]["type"]
        workers = [*([worker | {"targetId": "dead"}] if self.dead_worker else []), *([worker] if self.worker else [])]
        return {"targetInfos": [info for info in [*workers, *pages] if info["type"] == wanted]}

    def Page_getNavigationHistory(self, params):
        return {"currentIndex": 0, "entries": [{"url": "about:blank"}]}

    def Extensions_loadUnpacked(self, params):
        self.worker = True
        return {"id": "abc"}

    def Extensions_uninstall(self, params):
        self.worker = False
        return {}

    def Runtime_evaluate(self, params):
        script = params["expression"]
        if "arrive()" in script:
            self.runs += 1
            return {"result": {"value": self.runs}}
        if opening := re.match(r'openInGroup\("(.+)"\)', script):
            self.add_page(opening[1])
            return {"result": {"value": 7}}
        if script.startswith("leave("):
            self.runs -= 1
            return {"result": {"value": self.runs}}
        return {"result": {"value": True}}

    def add_page(self, url):
        target = f"page{len(self.pages) + 1}"
        self.pages[target] = url
        return target


class Tool:
    """The tool's side of the connection."""

    def __init__(self, socket):
        self.socket, self.heard, self.last = socket, [], 0

    async def ask(self, method, **params):
        self.last += 1
        await self.socket.send_json({"id": self.last, "method": method, "params": params})
        while True:
            message = await asyncio.wait_for(self.socket.receive_json(), 5)
            self.heard.append(message)
            if message.get("id") == self.last:
                return message


def address_in(folder):
    port, path = (folder / "DevToolsActivePort").read_text().split("\n")
    return f"ws://127.0.0.1:{port}{path}"


@asynccontextmanager
async def running(chrome):
    app = web.Application()
    app.router.add_get("/devtools", chrome.handle)
    runner = web.AppRunner(app, shutdown_timeout=0.1)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    relay = Relay(lambda: f"ws://127.0.0.1:{runner.addresses[0][1]}/devtools")
    folder = relay.start()
    async with aiohttp.ClientSession() as http:
        try:
            yield SimpleNamespace(relay=relay, folder=folder, http=http, address=address_in(folder))
        finally:
            await asyncio.to_thread(relay.stop)
            await runner.cleanup()


@asynccontextmanager
async def connected(chrome):
    async with running(chrome) as run, run.http.ws_connect(run.address) as socket:
        run.tool = Tool(socket)
        yield run


async def until(true):
    for _ in range(200):
        if true():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("it did not happen")


async def show(chrome, target, url="https://shop.example/"):
    session = f"session-of-{target}"
    await until(lambda: "Page.getNavigationHistory" in chrome.methods(session))
    await chrome.event("Page.frameNavigated", {"frame": {"id": "f", "url": url}}, session)
    await chrome.event("Page.domContentEventFired", {}, session)


async def test_the_tool_hears_nothing_of_what_rae_does():
    chrome = FakeChrome()
    async with connected(chrome) as run:
        assert (await run.tool.ask("Browser.getVersion"))["id"] == 1
        opened = await run.tool.ask("Target.createTarget", url="about:blank")
        await show(chrome, opened["result"]["targetId"])
        await until(lambda: "Page.bringToFront" in chrome.methods())
        await run.tool.ask("Browser.getVersion")
        assert [message["id"] for message in run.tool.heard] == [1, 2, 3]
        assert all("sessionId" not in message for message in run.tool.heard)


async def test_a_new_tab_opens_in_the_group_and_comes_to_the_front_with_its_page():
    chrome = FakeChrome()
    async with connected(chrome) as run:
        target = (await run.tool.ask("Target.createTarget", url="about:blank"))["result"]["targetId"]
        session = f"session-of-{target}"
        assert chrome.pages[target].startswith("about:blank#rae-")
        assert "Target.createTarget" not in chrome.methods()
        await until(lambda: "Page.getNavigationHistory" in chrome.methods(session))
        await chrome.event("Page.frameNavigated", {"frame": {"id": "f", "url": chrome.pages[target]}}, session)
        await asyncio.sleep(0.05)
        assert "Page.bringToFront" not in chrome.methods()
        await show(chrome, target)
        await until(lambda: "Page.bringToFront" in chrome.methods(session))
    label = next(m["params"] for m in chrome.asked if m["method"] == "Page.addScriptToEvaluateOnNewDocument")
    assert label["source"] == LABEL.read_text(encoding="utf-8") and label["worldName"] == "rae"


@pytest.mark.parametrize(
    "given,behind,to_front",
    [
        ({}, True, True),
        ({"background": True}, True, False),
        ({"newWindow": True}, None, False),
        ({"browserContextId": "own"}, None, False),
    ],
)
async def test_without_the_extension_a_tab_still_opens_behind_and_is_labelled(given, behind, to_front):
    chrome = FakeChrome(extensions=False)
    async with connected(chrome) as run:
        target = (await run.tool.ask("Target.createTarget", url="about:blank", **given))["result"]["targetId"]
        assert next(m["params"] for m in chrome.asked if m["method"] == "Target.createTarget").get("background") is behind
        session = f"session-of-{target}"
        await until(lambda: "Page.addScriptToEvaluateOnNewDocument" in chrome.methods(session))
        if to_front:
            await show(chrome, target)
            await until(lambda: "Page.bringToFront" in chrome.methods(session))
        else:
            await asyncio.sleep(0.05)
            assert "Page.bringToFront" not in chrome.methods()


async def test_a_tab_opened_by_a_page_of_rae_is_labelled_and_the_users_are_not():
    chrome = FakeChrome()
    async with connected(chrome) as run:
        target = (await run.tool.ask("Target.createTarget", url="about:blank"))["result"]["targetId"]
        await chrome.event("Target.targetCreated", {"targetInfo": {"type": "page", "targetId": "users", "url": "https://mail.example/"}})
        await chrome.event("Target.targetCreated", {"targetInfo": {"type": "page", "targetId": "popup", "url": "", "openerId": target}})
        await until(lambda: "Page.addScriptToEvaluateOnNewDocument" in chrome.methods("session-of-popup"))
        assert not chrome.methods("session-of-users")


async def test_the_end_of_a_run_gives_the_tabs_back():
    chrome = FakeChrome()
    async with connected(chrome) as run:
        target = (await run.tool.ask("Target.createTarget", url="about:blank"))["result"]["targetId"]
        await until(lambda: "Page.getNavigationHistory" in chrome.methods(f"session-of-{target}"))
    assert any("rae-leaves" in script for script in chrome.scripts())
    assert "leave([7])" in chrome.scripts()
    assert "Page.removeScriptToEvaluateOnNewDocument" in chrome.methods(f"session-of-{target}")
    assert not chrome.worker
    assert not run.folder.exists()


async def test_the_extension_stays_for_another_run():
    chrome = FakeChrome()
    chrome.worker, chrome.runs = True, 1
    async with connected(chrome) as run:
        await run.tool.ask("Target.createTarget", url="about:blank")
    assert chrome.worker and chrome.runs == 1
    assert "Extensions.loadUnpacked" not in chrome.methods()


async def test_the_extension_comes_back_when_another_run_removed_it():
    chrome = FakeChrome()
    async with connected(chrome) as run:
        await run.tool.ask("Target.createTarget", url="about:blank")
        chrome.worker = False
        await chrome.event("Target.detachedFromTarget", {"sessionId": WORKER}, BROWSER)
        real, chrome.Runtime_evaluate = chrome.Runtime_evaluate, lambda params: {"exceptionDetails": {"text": "gone"}}
        asking = asyncio.create_task(run.tool.ask("Target.createTarget", url="about:blank"))
        await until(lambda: chrome.methods().count("Extensions.loadUnpacked") == 2)
        chrome.Runtime_evaluate = real
        assert (await asking)["result"]["targetId"]


async def test_a_worker_that_no_longer_answers_does_not_keep_the_next_runs_from_their_group():
    chrome = FakeChrome()
    chrome.dead_worker = True
    async with connected(chrome) as run:
        target = (await run.tool.ask("Target.createTarget", url="about:blank"))["result"]["targetId"]
        assert chrome.pages[target].startswith("about:blank#rae-")
    assert not chrome.worker


async def test_a_run_that_ends_while_the_extension_starts_removes_it():
    chrome = FakeChrome()
    chrome.Runtime_evaluate = lambda params: {"result": {"value": False}}
    async with connected(chrome) as run:
        await until(lambda: chrome.worker)
        await run.tool.socket.close()
        await until(lambda: "Extensions.uninstall" in chrome.methods())
    assert not chrome.worker


async def test_a_tab_cut_short_before_its_site_answers_is_closed():
    chrome = FakeChrome()
    chrome.Target_closeTarget = lambda params: chrome.pages.pop(params["targetId"]) and {}
    async with connected(chrome) as run:
        slow = (await run.tool.ask("Target.createTarget", url="about:blank"))["result"]["targetId"]
        shown = (await run.tool.ask("Target.createTarget", url="about:blank"))["result"]["targetId"]
        chrome.pages["users"], chrome.pages[shown] = "about:blank", "https://shop.example/"
        assert slow in chrome.pages
    assert set(chrome.pages) == {"users", shown}


async def test_tabs_that_no_longer_answer_do_not_keep_the_extension_in_chrome():
    chrome = FakeChrome()
    async with connected(chrome) as run:
        for _ in range(3):
            await run.tool.ask("Target.createTarget", url="about:blank")
        await until(lambda: chrome.methods().count("Page.getNavigationHistory") == 3)
        chrome.silent_sessions = {f"session-of-{target}" for target in chrome.pages}
    assert not chrome.worker


async def test_a_tab_whose_opening_is_not_confirmed_is_used_and_not_opened_twice(monkeypatch):
    monkeypatch.setattr(working_tab_module, "_OPENING", 0.2)
    chrome = FakeChrome()
    async with connected(chrome) as run:
        await until(lambda: chrome.runs)
        real = chrome.Runtime_evaluate

        def grouping_forever(params):
            if "openInGroup" in params["expression"]:
                real(params)
                return {"exceptionDetails": {"text": "too long"}}
            return real(params)

        chrome.Runtime_evaluate = grouping_forever
        target = (await run.tool.ask("Target.createTarget", url="about:blank"))["result"]["targetId"]
        assert list(chrome.pages) == [target]
        assert "Target.createTarget" not in chrome.methods()


async def test_a_chrome_that_no_longer_answers_ends_the_connection(monkeypatch):
    monkeypatch.setattr(relay_module, "_WATCH", 0.1)
    chrome = FakeChrome()
    async with connected(chrome) as run:
        await run.tool.ask("Browser.getProtocol")
        chrome.silent = {"Browser.getVersion"}
        assert (await asyncio.wait_for(run.tool.socket.receive(), 5)).type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED)


async def test_a_refusal_reaches_the_tool_as_chrome_gave_it():
    async with running(FakeChrome(status=403)) as run:
        with pytest.raises(aiohttp.WSServerHandshakeError) as refused:
            await run.http.ws_connect(run.address)
        assert refused.value.status == 403


async def test_an_answer_that_comes_late_is_for_the_next_try(monkeypatch):
    monkeypatch.setattr(relay_module, "_TOOL_WAITS", 0.1)
    chrome = FakeChrome()
    chrome.allowed.clear()
    async with running(chrome) as run:
        for _ in range(2):
            with pytest.raises(aiohttp.WSServerHandshakeError):
                await run.http.ws_connect(run.address)
        chrome.allowed.set()
        await asyncio.sleep(0.05)
        async with run.http.ws_connect(run.address) as socket:
            assert (await Tool(socket).ask("Browser.getVersion"))["result"] == {}
        assert chrome.connections == 1


async def test_only_who_reads_the_file_can_connect():
    async with running(FakeChrome()) as run:
        assert run.folder.stat().st_mode & 0o077 == 0 or relay_module.shutil.os.name == "nt"
        with pytest.raises(aiohttp.WSServerHandshakeError) as refused:
            await run.http.ws_connect(run.address.rsplit("/", 1)[0] + "/guess")
        assert refused.value.status == 404


async def test_the_tool_learns_that_chrome_is_gone():
    chrome = FakeChrome()
    async with connected(chrome) as run:
        await run.tool.ask("Browser.getVersion")
        await chrome.socket.close()
        assert (await asyncio.wait_for(run.tool.socket.receive(), 5)).type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED)


def test_the_extension_can_only_group_tabs():
    manifest = json.loads((EXTENSION / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["permissions"] == ["tabGroups"]
    assert not {"host_permissions", "content_scripts", "externally_connectable"} & manifest.keys()
    for name in (manifest["background"]["service_worker"], *manifest["icons"].values()):
        assert (EXTENSION / name).is_file()


_A_CHROME_WITH_TABS = """
const tabs = [{ id: 1, groupId: -1, windowId: 1 }], groups = [], heard = [];
const chrome = {
  tabs: {
    onCreated: { addListener: (listener) => heard.push(listener) },
    create: async (given) => {
      const tab = { id: tabs.length + 1, groupId: -1, windowId: 1, ...given };
      tabs.push(tab);
      heard.forEach((listener) => listener(tab));
      return tab;
    },
    query: async ({ groupId }) => tabs.filter((tab) => groupId === undefined || tab.groupId === groupId),
    group: async ({ tabIds, groupId }) => {
      if (!groupId) groups.push({ id: (groupId = 100 + groups.length) });
      tabs.forEach((tab) => { if (tabIds.includes(tab.id)) tab.groupId = groupId; });
      return groupId;
    },
    ungroup: async (ids) => tabs.forEach((tab) => { if (ids.includes(tab.id)) tab.groupId = -1; }),
  },
  tabGroups: {
    query: async ({ title }) => groups.filter((group) => title === undefined || group.title === title),
    update: async (id, look) => Object.assign(groups.find((group) => group.id === id), look),
  },
};
const grouped = () => tabs.filter((tab) => tab.groupId !== -1).map((tab) => tab.id);
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
@pytest.mark.parametrize(
    "story,left",
    [
        ("await leave([a, b]);", []),
        ("tabs[0].groupId = 100; await leave([a, b]);", [1]),
        ("await chrome.tabs.create({ openerTabId: a, groupId: 100 }); await leave([a, b]);", []),
        ("groups[0].title = 'work'; await leave([a, b]);", [2, 3]),
        ("await arrive(); await leave([a]);", [2, 3]),
        ("await arrive(); await leave([a]); await leave([b]);", []),
        ("openInGroup('c'); await leave([a, b]);", []),
    ],
    ids=["end", "a tab of the user", "a tab the site opened", "renamed", "another run", "both runs", "still opening"],
)
def test_the_extension_takes_only_raes_tabs_out_of_the_group(story, left):
    script = f"""{_A_CHROME_WITH_TABS}{(EXTENSION / "rae-tabs.js").read_text(encoding="utf-8")}
(async () => {{
  await arrive();
  const [a, b] = await Promise.all([openInGroup("a"), openInGroup("b")]);
  if (groups.length !== 1 || grouped().length !== 2) throw new Error("two tabs, one group");
  {story}
  console.log(JSON.stringify(grouped()));
}})();"""
    done = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert done.stdout and json.loads(done.stdout) == left, done.stderr


class TestAgentMode:
    """What a run gives the browser server on this machine."""

    @pytest.fixture
    def agent(self, tmp_path, monkeypatch):
        from unittest.mock import patch

        from reverse_api.engines.claude.agent import ClaudeAutoEngineer

        monkeypatch.setattr("reverse_api.engines.agent.get_har_dir", lambda *args, **given: tmp_path / "har")
        monkeypatch.setattr("reverse_api.engines.base.get_scripts_dir", lambda *args, **given: tmp_path / "scripts")

        def make(provider, headless):
            with patch("reverse_api.engines.base.MessageStore"):
                return ClaudeAutoEngineer(
                    run_id="abc123", prompt="capture", output_dir=str(tmp_path), agent_provider=provider, headless=headless
                )

        return make

    def test_the_users_chrome_is_reached_through_the_relay_until_the_run_ends(self, agent):
        run = agent("chrome-mcp", False)
        server = run._browser_server()
        command = server.command()
        folder = command[command.index("--userDataDir") + 1]
        assert run._relay._folder is not None and str(run._relay._folder) == folder
        assert "--userDataDir" not in server.command(here=False)
        run._run_ended()
        assert run._relay is None
        assert not relay_module.Path(folder).exists()

    def test_a_relay_that_cannot_start_leaves_the_tool_connect_itself(self, agent, monkeypatch):
        monkeypatch.setattr(Relay, "start", lambda self: None)
        command = agent("chrome-mcp", False)._browser_server().command()
        assert "--autoConnect" in command and "--userDataDir" not in command

    @pytest.mark.parametrize("provider,headless,labelled", [("auto", False, True), ("auto", True, False), ("chrome-mcp", True, False)])
    def test_the_label_is_for_a_window_someone_sees(self, agent, provider, headless, labelled):
        run = agent(provider, headless)
        assert (str(LABEL) in run._browser_server().command()) is labelled
        assert run._relay is None
