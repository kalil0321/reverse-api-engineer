"""Manual capture against the installed Chrome, without a window: what a person does in it, over a connection of its own."""

import asyncio
import base64
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from reverse_api.browser.devtools import DevTools
from reverse_api.browser.launch import OwnChrome, chrome_program
from reverse_api.browser.window import WindowRecording

pytestmark = pytest.mark.skipif(
    chrome_program() is None or not (os.environ.get("CI") or os.environ.get("RAE_REAL_CHROME")),
    reason="starts the installed Chrome: runs in CI, or with RAE_REAL_CHROME=1",
)


class Site(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/upload":
            self.answer(body.hex(), "text/plain")
            return
        self.answer(json.dumps({"path": self.path, "name": "中文 café"}, ensure_ascii=False), "application/json; charset=utf-8")

    def do_GET(self):
        if self.path == "/old":
            self.send_response(302)
            self.send_header("Location", "/new?a=1")
            self.send_header("Set-Cookie", "sid=abc; Path=/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/slow":
            time.sleep(2)
        frame = "" if self.path.startswith("/frame") else f"<iframe src=/frame{self.path[1:]}></iframe>"
        script = "" if self.path.startswith("/frame") else f"<script>fetch('/api{self.path}', {{method: 'POST', body: 'q=1'}})</script>"
        self.answer(f"<title>{self.path}</title><a id=link target=_blank href=/linked>x</a>{frame}{script}", "text/html")

    def answer(self, text, kind):
        body = text.encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass  # the user left the page


@pytest.fixture
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


async def until(condition, within=60.0):
    end = time.monotonic() + within
    while not (found := condition()):
        assert time.monotonic() < end, "Chrome did not get there"
        await asyncio.sleep(0.05)
    return found


class Person:
    def __init__(self, address, recording, site):
        self.chrome, self.recording, self.site = DevTools(address, lambda *_: None), recording, site

    async def tabs(self):
        targets = (await self.chrome.call("Target.getTargets"))["targetInfos"]
        return {t["url"].removeprefix(self.site): t["targetId"] for t in targets if t["type"] == "page"}

    async def does(self, target, script):
        session = (await self.chrome.call("Target.attachToTarget", {"targetId": target, "flatten": True}))["sessionId"]
        await self.chrome.call("Runtime.evaluate", {"expression": script, "userGesture": True}, session)

    async def opens(self, path):
        """A tab the page opened. In the user's Chrome it may load before it is followed, so the person reloads it."""
        if self.recording.own_chrome:
            end = time.monotonic() + 60
            while path not in (tabs := await self.tabs()) or not self.recording.recorder.page_of(self.recording.tabs.get(tabs[path]) or ""):
                assert time.monotonic() < end, f"{path} is not recorded: {tabs}, {self.recording.tabs}, {self.recording.windows}"
                await asyncio.sleep(0.05)
            await self.does(tabs[path], "location.reload()")
        return await self.sees(path)

    async def sees(self, path):
        """Once the page has loaded and its API has answered."""
        exchanges = self.recording.recorder.exchanges
        await until(lambda: any(e.request["url"].endswith("/api" + path) and e.body for e in exchanges))
        return (await self.tabs())[path]

    async def closes(self, target):
        await self.chrome.call("Target.closeTarget", {"targetId": target})


@pytest.mark.parametrize("own_chrome", [False, True], ids=["raes", "users"])
def test_every_tab_of_the_window_is_recorded_and_no_other(tmp_path, monkeypatch, site, own_chrome):
    monkeypatch.setenv("RAE_HOME", str(tmp_path / "home"))
    har = tmp_path / "recording.har"

    async def browse(address):
        recording = WindowRecording(address, own_chrome=own_chrome)
        person = Person(address, recording, site)
        await person.chrome.open(10)
        if own_chrome:
            await person.chrome.call("Target.createTarget", {"url": site + "/private"})
            while "/private" not in await person.tabs():
                await asyncio.sleep(0.05)
        done = asyncio.create_task(recording.record(site + "/slow", har, threading.Event()))
        await until(lambda: done.done() or any(e.request["url"].endswith("/slow") for e in recording.recorder.exchanges))

        first = next(iter(recording.tabs))
        await person.does(first, f"location.href = '{site}/old'")  # leaves the slow page before it has loaded
        await person.sees("/new?a=1")
        await person.does(first, "document.getElementById('link').click()")
        linked = await person.opens("/linked")
        await person.does(first, "window.open('/popup', '_blank', 'width=300,height=300')")
        popup = await person.opens("/popup")
        await person.closes(first)
        await until(lambda: first not in recording.tabs)
        assert not done.done(), "closing the first tab ends nothing"
        await person.does(linked, "location.href = '/after'")
        await person.sees("/after")
        # Chrome gives a Blob through getRequestPostData instead of inline with the request.
        await person.does(linked, "fetch('/upload', {method: 'POST', body: new Blob([new Uint8Array([0, 255, 128, 1])])})")
        await until(lambda: any(e.request["url"] == site + "/upload" and e.body for e in recording.recorder.exchanges))
        if own_chrome:
            private = (await person.tabs())["/private"]
            await person.does(private, "fetch('/api/later', {method: 'POST', body: ''})")
            await person.chrome.call("Target.createTarget", {"url": site + "/elsewhere", "newWindow": True})
            await asyncio.sleep(0.5)
        for tab in (linked, popup):
            await person.closes(tab)
        await asyncio.wait_for(done, 30)
        if own_chrome:
            assert {"/private", "/elsewhere"} <= set(await person.tabs()), "the user's other windows stay open"
            await person.chrome.call("Browser.close")
        await person.chrome.close()

    with OwnChrome(chrome_program(), "--headless=new") as address:
        asyncio.run(asyncio.wait_for(browse(address), 300))

    entries = json.loads(har.read_text(encoding="utf-8"))["log"]["entries"]
    seen = {e["request"]["url"].removeprefix(site): e for e in entries}
    assert {"/old", "/new?a=1", "/api/new?a=1", "/linked", "/api/linked", "/popup", "/api/popup", "/after", "/api/after"} <= set(seen)
    assert not [url for url in seen if "private" in url or "elsewhere" in url or "later" in url]
    assert "/framenew?a=1" in seen, "a frame of the page"
    assert seen["/old"]["response"]["redirectURL"] == site + "/new?a=1" and seen["/old"]["response"]["cookies"] == [{"name": "sid", "value": "abc"}]
    assert {"name": "sid", "value": "abc"} in seen["/new?a=1"]["request"]["cookies"]
    call = seen["/api/linked"]
    assert call["request"]["postData"]["text"] == "q=1" and call["response"]["status"] == 200
    assert json.loads(call["response"]["content"]["text"])["name"] == "中文 café"
    assert "<title>/linked</title>" in seen["/linked"]["response"]["content"]["text"]
    upload = seen["/upload"]
    received = bytes.fromhex(upload["response"]["content"]["text"])
    posted = upload["request"]["postData"]
    assert posted["encoding"] == "base64"
    assert base64.b64decode(posted["text"], validate=True) == received == b"\x00\xff\x80\x01"
    assert upload["request"]["bodySize"] == len(received)


@pytest.mark.parametrize("own_chrome", [False, True], ids=["raes", "users"])
def test_the_start_page_opens_what_is_typed_and_is_shown_on_no_site(tmp_path, monkeypatch, site, own_chrome):
    monkeypatch.setenv("RAE_HOME", str(tmp_path / "home"))
    har = tmp_path / "recording.har"

    async def browse(address):
        recording = WindowRecording(address, own_chrome=own_chrome, prompt="the jobs of this site")
        person, stop = Person(address, recording, site), threading.Event()
        await person.chrome.open(10)
        done = asyncio.create_task(recording.record(None, har, stop))
        await until(lambda: done.done() or any(recording.tabs.values()))
        tab = next(iter(recording.tabs))

        async def value(expression):
            session = (await person.chrome.call("Target.attachToTarget", {"targetId": tab, "flatten": True}))["sessionId"]
            given = {"expression": expression, "returnByValue": True}
            return (await person.chrome.call("Runtime.evaluate", given, session))["result"].get("value")

        async def shows(expression):
            end = time.monotonic() + 30
            while not await value(expression):
                assert time.monotonic() < end, expression
                await asyncio.sleep(0.05)

        def types(text):
            return person.does(tab, f"document.getElementById('where').value = '{text}'; document.querySelector('form').requestSubmit()")

        await shows("document.querySelector('#asked em')?.textContent === 'the jobs of this site'")
        await types("http://")
        await shows("document.getElementById('refused')?.hidden === false && document.getElementById('where').value === 'http://'")
        await types(site.removeprefix("http://") + "/page")
        await person.sees("/page")
        assert await value("document.referrer") == ""
        await person.recording._ask_where(recording.tabs[tab])
        assert await value("document.title") == "/page", "a site is not shown rae's page, nor what was asked"
        stop.set()
        await asyncio.wait_for(done, 30)
        if own_chrome:
            await person.chrome.call("Browser.close")
        await person.chrome.close()

    with OwnChrome(chrome_program(), "--headless=new") as address:
        asyncio.run(asyncio.wait_for(browse(address), 120))

    entries = json.loads(har.read_text(encoding="utf-8"))["log"]["entries"]
    assert {site + "/page", site + "/api/page"} <= {e["request"]["url"] for e in entries}


def test_a_stop_keeps_the_capture_and_leaves_no_chrome(tmp_path, monkeypatch, site):
    from reverse_api.browser.manual import ManualBrowser

    monkeypatch.setenv("RAE_HOME", str(tmp_path / "home"))
    started = []

    class Headless(OwnChrome):
        def __init__(self, program, stop):
            super().__init__(program, "--headless=new", stop=stop)
            started.append(self)

    monkeypatch.setattr("reverse_api.browser.manual.OwnChrome", Headless)
    monkeypatch.setattr("signal.signal", lambda *_: None)
    browser = ManualBrowser("run1", "p", output_dir=str(tmp_path))
    answered, reply = threading.Event(), Site.answer
    monkeypatch.setattr(Site, "answer", lambda self, *given: (reply(self, *given), "/api" in self.path and answered.set()))
    threading.Thread(target=lambda: (answered.wait(60), time.sleep(1), browser.stop()), daemon=True).start()
    assert browser.start(site + "/page") == browser.har_path
    assert browser.stopped and started[0]._process.poll() is not None
    assert json.loads(browser.har_path.read_text(encoding="utf-8"))["log"]["entries"]
    assert json.loads(browser.metadata_path.read_text(encoding="utf-8"))["run_id"] == "run1"
