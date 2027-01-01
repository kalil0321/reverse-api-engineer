"""Manual capture without a browser: which one is asked for, what is attached to, and how events become a HAR."""

import asyncio
import json
import sys
import threading
import time
from concurrent.futures import Future
from unittest.mock import MagicMock

import click
import pytest

from reverse_api.browser import launch, manual
from reverse_api.browser.address import typed_address
from reverse_api.browser.chrome import AutoConnectStatus
from reverse_api.browser.devtools import DevToolsError, DevToolsTimeout
from reverse_api.browser.har import Recorder
from reverse_api.browser.start import start_page
from reverse_api.browser.window import WindowRecording
from reverse_api.config import ConfigManager
from reverse_api.privacy.capture import masked_file
from reverse_api.privacy.masking import Masker
from reverse_api.privacy.vault import Vault
from reverse_api.runs import capture, context


@pytest.fixture
def config(tmp_path, monkeypatch):
    config = ConfigManager(tmp_path / "config.json")
    monkeypatch.setattr(context, "config_manager", config)
    return config


def answering(answer):
    asked = Future()
    if answer is not None:
        asked.set_result(answer)
    session = MagicMock(on_stop=None, stopping=False)
    session.stops_with = lambda stop: setattr(session, "on_stop", stop) or True
    session.ask_user.return_value = asked
    return session


@pytest.mark.parametrize("answer", ["mine", "rae"])
def test_the_browser_is_asked_for_once(config, answer):
    session = answering(answer)
    assert capture._manual_browser(session) == answer
    assert capture._manual_browser(session) == answer and session.ask_user.call_count == 1
    assert config.get("manual_browser") == answer and session.on_stop is None


@pytest.mark.parametrize("answer", ["", "firefox"])
def test_another_answer_uses_raes_browser_and_asks_again(config, answer):
    session = answering(answer)
    assert capture._manual_browser(session) == "rae"
    assert config.get("manual_browser") is None


def test_no_session_means_raes_browser(config):
    assert capture._manual_browser(None) == "rae"


def test_a_stop_at_the_question_starts_nothing(config, monkeypatch):
    session = answering(None)
    monkeypatch.setattr("reverse_api.repl.ledger.active", lambda: session)
    threading.Timer(0.2, lambda: session.on_stop()).start()
    assert capture.run_manual_capture(prompt="p") == {"error": "interrupted", "kept": False}


@pytest.mark.parametrize("when", ["before the question", "before the browser"])
def test_a_stop_before_the_browser_opens_opens_none(config, monkeypatch, tmp_path, when):
    session = answering("rae")
    turns = iter([when == "before the browser", False])
    session.stops_with = lambda _stop: next(turns)
    monkeypatch.setattr("reverse_api.repl.ledger.active", lambda: session)
    monkeypatch.setattr(capture, "_require_browser", lambda _own_chrome: None)
    if when == "before the question":
        session.ask_user.return_value = Future()
    monkeypatch.setattr("reverse_api.browser.manual.ManualBrowser.start", lambda *_args, **_kwargs: pytest.fail("it was stopped"))
    assert capture.run_manual_capture(prompt="p", output_dir=str(tmp_path)) == {"error": "interrupted", "kept": False}


def test_the_users_chrome_must_accept_connections(config, monkeypatch):
    refused = AutoConnectStatus(False, "Chrome remote debugging is not enabled")
    monkeypatch.setattr("reverse_api.browser.chrome.check_chrome_connection", lambda get: ("x", refused))
    with pytest.raises(click.ClickException, match="not enabled.*chrome://inspect"):
        capture._require_browser(True)


def test_without_chrome_the_message_names_the_extra(config, monkeypatch):
    monkeypatch.setattr(launch, "chrome_program", lambda: None)
    monkeypatch.setitem(__import__("sys").modules, "playwright.sync_api", None)
    with pytest.raises(click.ClickException) as refused:
        capture._require_browser(False)
    assert "reverse-api-engineer[manual]" in refused.value.message and "playwright install chromium" in refused.value.message


class FakeChrome:
    """Answers commands and notes them. ``windows`` gives the window of each tab; the recorded one is window 2."""

    def __init__(self, windows, slow_start=False):
        self.windows, self.calls, self.slow_start = windows, [], slow_start
        self.closed, self.failure = asyncio.Event(), None

    async def open(self, timeout):
        if self.slow_start:
            await asyncio.sleep(timeout)

    async def close(self):
        pass

    async def call(self, method, params=None, session=None, timeout=0):
        self.calls.append((method, params, session))
        return {
            "Target.createTarget": {"targetId": "ours"},
            "Target.attachToTarget": {"sessionId": f"s-{(params or {}).get('targetId')}"},
            "Target.getTargets": {"targetInfos": [{"targetId": target, "type": "page"} for target in self.windows]},
            "Browser.getWindowForTarget": {"windowId": self.windows.get((params or {}).get("targetId"))},
            "Page.getFrameTree": {"frameTree": {"frame": {"id": "f", "url": "about:blank"}}},
        }.get(method, {})

    def named(self, wanted):
        return {params["targetId"] for method, params, _ in self.calls if method == wanted}


class Capture:
    """A capture of the user's Chrome under way."""

    def __init__(self, tmp_path, chrome):
        self.recording = WindowRecording("ws://x", own_chrome=True)
        self.recording.chrome = self.recording.recorder.chrome = self.chrome = chrome
        self.har, self.stop = tmp_path / "r.har", threading.Event()

    async def start(self, url="https://a.example"):
        self.done = asyncio.create_task(self.recording.record(url, self.har, self.stop, accept_within=30))
        await asyncio.sleep(0.15)
        return self

    async def opens(self, *tabs):
        await self._until(lambda: self.recording.windows)
        for target, opener in tabs:
            self.recording._event("Target.targetCreated", {"targetInfo": {"targetId": target, "type": "page", "url": "", "openerId": opener}}, None)
        await self._until(lambda: not self.recording._arriving)
        await asyncio.sleep(0.15)

    async def _until(self, true):
        for _ in range(250):
            if true():
                return
            await asyncio.sleep(0.02)

    def closes(self, target):
        self.recording._event("Target.targetDestroyed", {"targetId": target}, None)

    async def ends(self):
        self.stop.set()
        return await asyncio.wait_for(self.done, 5)


async def test_the_first_page_is_opened_once_its_tab_is_ready(tmp_path):
    capture = await Capture(tmp_path, chrome := FakeChrome({"ours": 2})).start()
    await capture.ends()
    sent = [method for method, _, session in chrome.calls if session == "s-ours"]
    assert sent.index("Network.enable") < sent.index("Runtime.evaluate") < sent.index("Page.navigate")


class AskingChrome(FakeChrome):
    """Its user answers the start page with ``typed``, or goes elsewhere by the address bar."""

    def __init__(self, typed):
        super().__init__({"ours": 2})
        self.typed = typed

    async def call(self, method, params=None, session=None, timeout=0):
        answer = await super().call(method, params, session, timeout)
        if method != "Runtime.evaluate" or "<form>" not in params["expression"]:
            return answer
        assert timeout is None, "the user takes the time they want"
        if self.typed is None:
            raise DevToolsError("Inspected target navigated or closed")
        return {"result": {"value": self.typed}}


@pytest.mark.parametrize(("typed", "opened"), [("shop.example/jobs", ["https://shop.example/jobs"]), (None, [])])
async def test_without_an_address_a_page_asks_for_one(tmp_path, typed, opened):
    capture = await Capture(tmp_path, chrome := AskingChrome(typed)).start(None)
    assert await capture.ends() is True
    assert [params["url"] for method, params, _ in chrome.calls if method == "Page.navigate"] == opened


@pytest.mark.parametrize(
    ("typed", "opened"),
    [
        (" jobs.example.com/x?a=1 ", "https://jobs.example.com/x?a=1"),
        ("http://a.example", "http://a.example"),
        ("localhost:3000/a", "http://localhost:3000/a"),
        ("127.0.0.1:8000", "http://127.0.0.1:8000"),
        ("openai", "https://www.google.com/search?q=openai"),
        ("LOCALHOST", "http://LOCALHOST"),
        ("[::1]:8000/x", "http://[::1]:8000/x"),
        ("intranet:8080/report?ticket=example", "http://intranet:8080/report?ticket=example"),
        ("intranet?ticket=example", "http://intranet?ticket=example"),
        ("https://a.example/two words", "https://a.example/two%20words"),
        ("intranet/reports/Q1 draft?ticket=example", "http://intranet/reports/Q1%20draft?ticket=example"),
        ("intranet/ Q1 draft?ticket=example", "http://intranet/%20Q1%20draft?ticket=example"),
        ("//intranet/reports/Q1 draft", "http://intranet/reports/Q1%20draft"),
        ("payroll ?ticket=example", "http://payroll%20?ticket=example"),
        ("a.example/go?next=https://b.example", "https://a.example/go?next=https://b.example"),
        ("//payroll", "http://payroll"),
        ("payroll.internal? ticket=example", "https://payroll.internal?%20ticket=example"),
        ("C:\\HR\\pay report.xlsx", "http://%20C:\\HR\\pay%20report.xlsx"),
        ("payroll.internal#Q1 draft", "https://payroll.internal#Q1%20draft"),
        ("payroll.internal? token", "https://payroll.internal?%20token"),
        ("localhost# Q1 draft", "http://localhost#%20Q1%20draft"),
        ("localhost? Q1 draft", "http://localhost?%20Q1%20draft"),
        ("payroll.internal-a# Q1 draft", "https://payroll.internal-a#%20Q1%20draft"),
        ("payroll-a# Q1 draft", "http://payroll-a#%20Q1%20draft"),
        ("/example.com/team/pay report.csv", "http://%20/example.com/team/pay%20report.csv"),
        ("///example.com/team/private.csv", "http://%20///example.com/team/private.csv"),
        ("C:/HR/pay report.xlsx", "http://%20C:/HR/pay%20report.xlsx"),
        ("\\\\files\\pay.xlsx", "http://%20\\\\files\\pay.xlsx"),
        ("~/pay.xlsx", "http://%20~/pay.xlsx"),
        ("a# Q1 draft", "http://a#%20Q1%20draft"),
        ("jobs in C# and Java", "https://www.google.com/search?q=jobs+in+C%23+and+Java"),
        ("jobs in C# in Paris?", "https://www.google.com/search?q=jobs+in+C%23+in+Paris%3F"),
        ("jobs at example.com & co", "https://www.google.com/search?q=jobs+at+example.com+%26+co"),
    ],
)
def test_what_is_typed_is_opened_as_the_address_bar_would(typed, opened):
    assert typed_address(typed) == opened


@pytest.mark.parametrize(
    ("prompt", "site"),
    [
        ("jobs of https://user:pw@shop.example?token=example", "https://shop.example"),
        ("jobs of HTTPS://user@intranet/report", "HTTPS://intranet"),
        ("jobs of https://127.0.0.1:8443/jobs", "https://127.0.0.1:8443"),
        ("jobs of shop.com, all of them", "shop.com"),
        ("jobs of shop.com.au/jobs", "shop.com.au"),
        ("jobs of shop.com:8443.", "shop.com:8443"),
        ("jobs of https://intranet?ticket=example", "https://intranet"),
        ("jobs of http://shop.example/x, all of them", "http://shop.example"),
        ("see https://shop.example.", "https://shop.example"),
        ("all the jobs", ""),
    ],
)
def test_the_start_page_offers_the_site_alone(prompt, site):
    script = start_page(prompt)
    assert json.loads(script[script.index('({"html"') + 1 : -1])["site"] == site


async def test_an_address_chrome_refuses_is_asked_again(tmp_path):
    class Refusing(AskingChrome):
        async def call(self, method, params=None, session=None, timeout=0):
            answer = await super().call(method, params, session, timeout)
            if method == "Page.navigate" and params["url"] == "http://":
                self.typed = "shop.example"
                raise DevToolsError("Cannot navigate to invalid URL")
            return answer

    capture = await Capture(tmp_path, chrome := Refusing("http://")).start(None)
    await capture.ends()
    assert [params["url"] for method, params, _ in chrome.calls if method == "Page.navigate"] == ["http://", "https://shop.example"]
    again = [params["expression"] for method, params, _ in chrome.calls if method == "Runtime.evaluate"][-1]
    assert '"refused": true' in again and '"site": "http://"' in again


async def test_a_page_too_slow_to_answer_leaves_the_form_working(tmp_path):
    class Silent(AskingChrome):
        async def call(self, method, params=None, session=None, timeout=0):
            answer = await super().call(method, params, session, timeout)
            if method == "Page.navigate" and params["url"] == "https://slow.example":
                self.typed = "shop.example"
                raise DevToolsTimeout("no answer")
            return answer

    capture = await Capture(tmp_path, chrome := Silent("slow.example")).start(None)
    await capture.ends()
    assert [params["url"] for method, params, _ in chrome.calls if method == "Page.navigate"] == ["https://slow.example", "https://shop.example"]
    asked = [params["expression"] for method, params, _ in chrome.calls if method == "Runtime.evaluate" and "shown" in params["expression"]]
    shown = [json.loads(script[script.index('({"html"') + 1 : -1])["shown"] for script in asked]
    assert shown == [False, True]


@pytest.mark.parametrize("waiting", [True, False])
async def test_restored_pages_stay_out_of_the_capture_but_new_windows_and_tabs_are_recorded(tmp_path, waiting):
    recording = WindowRecording("ws://x", own_chrome=False)

    def attach(name, url, held):
        info = {"targetId": name, "type": "page", "url": url}
        recording._event("Target.attachedToTarget", {"targetInfo": info, "sessionId": f"s-{name}", "waitingForDebugger": held}, None)

    class Restoring(FakeChrome):
        async def call(self, method, params=None, session=None, timeout=0):
            if method == "Target.setDiscoverTargets":
                info = {"targetId": "late", "type": "page", "url": "https://old.example/late"}
                recording._event("Target.targetCreated", {"targetInfo": info}, None)
            if method == "Target.setAutoAttach" and session is None:
                attach("first", "about:blank", False)
                attach("old", "https://old.example/", waiting)
            if method == "Page.getFrameTree" and session in ("s-first", "s-old"):
                return {"frameTree": {"frame": {"id": "f", "url": "https://old.example/"}}}
            return await super().call(method, params, session, timeout)

    recording.chrome = recording.recorder.chrome = chrome = Restoring({})
    await recording._open("https://a.example")
    attach("late", "https://old.example/late", False)
    attach("window", "https://new.example/", False)
    attach("tab", "https://new.example/tab", True)
    await asyncio.gather(*recording._tasks)
    for name in ("old", "late", "window", "tab"):
        request = {"url": f"https://{name}.example/", "method": "GET", "headers": {}}
        recording._event("Network.requestWillBeSent", {"requestId": name, "request": request}, f"s-{name}")
    har = tmp_path / "recording.har"
    recording.recorder.save(har)
    log = json.loads(har.read_text(encoding="utf-8"))["log"]
    assert {page["id"] for page in log["pages"]} == set(recording.tabs) == {"first", "window", "tab"}
    assert {entry["pageref"] for entry in log["entries"]} == {"window", "tab"}
    assert [session for method, _, session in chrome.calls if method == "Page.getFrameTree"] == ["s-window"]
    assert not any(method == "Network.enable" and session in ("s-old", "s-late") for method, _, session in chrome.calls)
    if waiting:
        assert ("Runtime.runIfWaitingForDebugger", {}, "s-old") in chrome.calls


async def test_a_tab_that_opens_at_the_last_moment_is_the_one_recorded(monkeypatch):
    recording, slept = WindowRecording("ws://x", own_chrome=False), []

    async def sleep(seconds):
        slept.append(seconds)
        if len(slept) == 100:
            recording.tabs["first"], recording._pages["first"] = "s-first", "about:blank"

    monkeypatch.setattr("reverse_api.browser.window.asyncio.sleep", sleep)
    assert await recording._empty_tab() == "first" and len(slept) == 100


@pytest.mark.parametrize("blank", ["later", "never", "never, and late"])
async def test_the_start_page_waits_for_an_empty_tab(tmp_path, blank):
    recording, stop = WindowRecording("ws://x", own_chrome=False, prompt="jobs"), threading.Event()

    def opens(name, url):
        info = {"targetId": name, "type": "page", "url": url}
        recording._event("Target.attachedToTarget", {"targetInfo": info, "sessionId": f"s-{name}", "waitingForDebugger": True}, None)

    class Restoring(AskingChrome):
        async def call(self, method, params=None, session=None, timeout=0):
            if method == "Target.setAutoAttach" and session is None:
                if blank == "never, and late":
                    asyncio.get_running_loop().call_later(2.3, opens, "restored", "https://old.example")
                else:
                    opens("restored", "https://old.example")
                if blank == "later":
                    asyncio.get_running_loop().call_later(0.3, opens, "first", "about:blank")
            if method == "Target.createTarget":
                opens("first", "about:blank")
            if method == "Page.navigate":
                stop.set()
            return await super().call(method, params, session, timeout)

    recording.chrome = recording.recorder.chrome = chrome = Restoring("shop.example")
    await asyncio.wait_for(recording.record(None, tmp_path / "r.har", stop), 10)
    assert [session for method, _, session in chrome.calls if method == "Page.navigate"] == ["s-first"]
    assert ("Target.createTarget" in [method for method, _, _ in chrome.calls]) == (blank != "later")


@pytest.mark.parametrize(("socket", "prompt"), [("ws://127.0.0.1:9222/x", "jobs"), ("ws://chrome.example/x", "")])
def test_the_prompt_is_not_sent_to_a_chrome_elsewhere(tmp_path, monkeypatch, socket, prompt):
    from reverse_api.browser import manual

    given = {}

    class Recording:
        def __init__(self, address, **options):
            given.update(options)

        async def record(self, *_args, **_kwargs):
            return True

    monkeypatch.setattr(manual, "user_chrome_socket", lambda: socket)
    monkeypatch.setattr(manual, "WindowRecording", Recording)
    manual.ManualBrowser("a1", "jobs", str(tmp_path), own_chrome=True)._record(None)
    assert given["prompt"] == prompt


async def test_a_stop_before_the_first_page_leaves_no_window(tmp_path):
    class Slow(FakeChrome):
        async def call(self, method, params=None, session=None, timeout=0):
            if method == "Runtime.evaluate":
                await asyncio.sleep(10)
            return await super().call(method, params, session, timeout)

    capture = await Capture(tmp_path, chrome := Slow({"ours": 2})).start()
    await capture.ends()
    assert chrome.named("Target.closeTarget") == {"ours"}


@pytest.mark.parametrize(("refused", "opens"), [("Network.enable", False), ("Page.getFrameTree", True)])
async def test_only_a_tab_that_cannot_be_recorded_ends_the_capture(tmp_path, refused, opens):
    recording, stop = WindowRecording("ws://x", own_chrome=False), threading.Event()

    class Refusing(FakeChrome):
        async def call(self, method, params=None, session=None, timeout=0):
            if method == refused:
                raise DevToolsError("refused")
            if method == "Target.setAutoAttach" and session is None:
                for name, url in (("restored", "https://old.example"), ("first", "about:blank")):
                    info = {"targetId": name, "type": "page", "url": url}
                    recording._event("Target.attachedToTarget", {"targetInfo": info, "sessionId": f"s-{name}", "waitingForDebugger": False}, None)
            if method == "Page.navigate":
                stop.set()
            return await super().call(method, params, session, timeout)

    recording.chrome = recording.recorder.chrome = chrome = Refusing({"first": 1})
    done = recording.record("https://a.example", tmp_path / "r.har", stop)
    if opens:
        await asyncio.wait_for(done, 5)
    else:
        with pytest.raises(DevToolsError, match="did not let rae record"):
            await asyncio.wait_for(done, 5)
    assert [session for method, _, session in chrome.calls if method == "Page.navigate"] == (["s-first"] if opens else [])


def test_the_start_page_says_what_was_asked_and_offers_its_site():
    script = start_page('jobs at shop.com</script><script>x()</script> "now"')
    given = json.loads(script[script.index('({"html"') + 1 : -1])
    assert given["asked"] == 'jobs at shop.com</script><script>x()</script> "now"' and given["site"] == "shop.com"
    assert "http" not in given["html"], "it asks nothing of any site"


async def test_only_the_recorded_window_is_attached_to(tmp_path):
    capture = await Capture(tmp_path, chrome := FakeChrome({"ours": 2, "tab": 2, "private": 1, "popup": 3, "from-private": 4})).start()
    await capture.opens(("tab", None), ("private", None), ("popup", "ours"), ("from-private", "private"))
    assert chrome.named("Target.attachToTarget") == {"ours", "tab", "popup"}
    capture.closes("ours")
    await asyncio.sleep(0.5)
    assert not capture.done.done()
    assert await capture.ends() is True
    assert chrome.named("Target.closeTarget") == {"tab", "popup"}
    assert not any(method == "Browser.close" for method, *_ in chrome.calls), "the user's Chrome stays open"


async def test_a_tab_that_a_popup_opens_in_the_users_window_is_left_alone(tmp_path):
    capture = await Capture(tmp_path, chrome := FakeChrome({"ours": 2, "popup": 3, "private": 1, "stray": 1})).start()
    await capture.opens(("popup", "ours"), ("stray", "popup"))
    await capture.ends()
    assert chrome.named("Target.attachToTarget") == {"ours", "popup"} == chrome.named("Target.closeTarget")


async def test_a_tab_moved_to_the_users_window_is_no_longer_recorded(tmp_path):
    capture = await Capture(tmp_path, chrome := FakeChrome({"ours": 2, "moved": 2, "private": 1})).start()
    await capture.opens(("moved", None))
    chrome.windows["moved"] = 1
    await asyncio.sleep(0.9)
    capture.recording._event("Network.requestWillBeSent", {"requestId": "1", "request": {"url": "https://bank.example"}}, "s-moved")
    await capture.ends()
    assert ("Target.detachFromTarget", {"sessionId": "s-moved"}, None) in chrome.calls
    assert chrome.named("Target.closeTarget") == {"ours"} and "bank.example" not in capture.har.read_text(encoding="utf-8")


async def test_what_a_moved_tab_did_before_it_was_noticed_is_dropped(tmp_path):
    capture = await Capture(tmp_path, chrome := FakeChrome({"ours": 2, "moved": 2, "private": 1, "later": 5})).start()
    await capture.opens(("moved", None))
    chrome.windows["moved"] = 1
    capture.recording._event("Target.targetInfoChanged", {"targetInfo": {"targetId": "moved", "url": "https://bank.example"}}, None)
    request = {"requestId": "1", "request": {"url": "https://bank.example"}, "wallTime": time.time()}
    capture.recording._event("Network.requestWillBeSent", request, "s-moved")
    await asyncio.sleep(0.9)
    await capture.opens(("later", "moved"))  # it is the user's again: so are its popups
    await capture.ends()
    assert "bank.example" not in capture.har.read_text(encoding="utf-8") and "later" not in chrome.named("Target.attachToTarget")


async def test_the_window_a_tab_is_moved_to_never_becomes_a_recorded_one(tmp_path):
    capture = await Capture(tmp_path, chrome := FakeChrome({"ours": 2, "moved": 2, "private": 1})).start()
    await capture.opens(("moved", None))
    chrome.windows.update(moved=1, late=1)
    del chrome.windows["private"]  # its last tab of the user's is closed: the window is theirs all the same
    await capture.opens(("popup", "moved"), ("late", None))
    await asyncio.sleep(0.8)
    await capture.ends()
    assert chrome.named("Target.attachToTarget") == {"ours", "moved"} and chrome.named("Target.closeTarget") == {"ours"}


async def test_a_window_the_user_made_with_a_moved_tab_stays_theirs(tmp_path):
    capture = await Capture(tmp_path, chrome := FakeChrome({"ours": 2, "moved": 2})).start()
    await capture.opens(("moved", None))
    chrome.windows.update(moved=7, link=7)
    await capture.opens(("link", "ours"))  # a recorded page opens a link, which Chrome puts there
    await asyncio.sleep(0.8)
    chrome.windows["private"] = 7
    await capture.opens(("private", None))
    await capture.ends()
    assert chrome.named("Target.attachToTarget") == {"ours", "moved"} and chrome.named("Target.closeTarget") == {"ours"}


async def test_what_a_socket_says_after_the_move_is_dropped(tmp_path):
    capture = await Capture(tmp_path, chrome := FakeChrome({"ours": 2, "moved": 2, "private": 1})).start()
    await capture.opens(("moved", None))
    event, now = capture.recording._event, time.time()
    event("Network.webSocketCreated", {"requestId": "1", "url": "wss://a.example"}, "s-moved")
    event("Network.webSocketWillSendHandshakeRequest", {"requestId": "1", "request": {}, "wallTime": now - 9, "timestamp": 1.0}, "s-moved")
    for text, at in (("before", 2.0), ("after", 11.0)):
        event("Network.webSocketFrameReceived", {"requestId": "1", "timestamp": at, "response": {"payloadData": text}}, "s-moved")
    chrome.windows["moved"] = 1
    await asyncio.sleep(0.8)
    await capture.ends()
    assert "before" in (saved := capture.har.read_text(encoding="utf-8")) and "after" not in saved


async def test_a_stop_just_after_the_last_tab_is_a_stop(tmp_path):
    capture = await Capture(tmp_path, FakeChrome({"ours": 2})).start()
    capture.closes("ours")
    await asyncio.sleep(0.15)
    assert await capture.ends() is True


async def test_a_tab_moved_while_the_others_are_closed_stays_open(tmp_path):
    chrome = FakeChrome({"ours": 2, "moved": 2, "private": 1})
    capture, plain = Capture(tmp_path, chrome), chrome.call

    async def call(method, params=None, session=None, timeout=0):
        if method == "Target.closeTarget":
            chrome.windows["moved"] = 1
        return await plain(method, params, session)

    chrome.call = call
    await capture.start()
    await capture.opens(("moved", None))
    await capture.ends()
    assert chrome.named("Target.closeTarget") == {"ours"}


async def test_a_window_whose_tabs_cannot_all_be_placed_is_not_recorded(tmp_path):
    chrome = FakeChrome({"ours": 2, "popup": 3, "private": 1})
    capture, plain = Capture(tmp_path, chrome), chrome.call

    async def call(method, params=None, session=None, timeout=0):
        if method == "Browser.getWindowForTarget" and params["targetId"] == "private":
            raise DevToolsError("no answer")
        return await plain(method, params, session)

    chrome.call = call
    await capture.start()
    await capture.opens(("popup", "ours"))
    await asyncio.sleep(0.6)
    await capture.ends()
    assert chrome.named("Target.attachToTarget") == {"ours"}


@pytest.mark.parametrize("slow", ["the popup's window", "a tab being closed"])
async def test_a_popup_is_recorded_on_a_busy_machine(tmp_path, slow):
    chrome = FakeChrome({"ours": 2, "popup": 3, "closing": 1})
    capture, plain, asked = Capture(tmp_path, chrome), chrome.call, []

    async def call(method, params=None, session=None, timeout=0):
        target = (params or {}).get("targetId")
        if method == "Browser.getWindowForTarget" and target == ("popup" if slow == "the popup's window" else "closing"):
            asked.append(target)
            if target == "closing" and len(asked) == 9:
                del chrome.windows["closing"]
            if target == "closing" or len(asked) < 15:
                raise DevToolsError("No target with given id")
        return await plain(method, params, session)

    chrome.call = call
    await capture.start()
    await capture.opens(("popup", "ours"))
    await asyncio.sleep(1.2)
    await capture.ends()
    assert "popup" in chrome.named("Target.attachToTarget")


async def test_a_popup_of_a_popup_is_recorded_when_both_come_at_once(tmp_path):
    capture = await Capture(tmp_path, chrome := FakeChrome({"ours": 2, "a": 3, "b": 4})).start()
    await capture.opens(("a", "ours"), ("b", "a"))
    await capture.ends()
    assert chrome.named("Target.attachToTarget") == {"ours", "a", "b"}


async def test_a_stop_while_the_window_opens_closes_it(tmp_path):
    chrome = FakeChrome({"ours": 2})
    capture, plain = Capture(tmp_path, chrome), chrome.call

    async def call(method, params=None, session=None, timeout=0):
        if method == "Target.createTarget":
            await asyncio.sleep(0.5)
        return await plain(method, params, session)

    chrome.call = call
    await capture.start()
    assert await capture.ends() is True and chrome.named("Target.closeTarget") == {"ours"}


async def test_a_tab_opened_by_the_last_one_keeps_the_capture_going(tmp_path):
    capture = await Capture(tmp_path, FakeChrome({"ours": 2, "next": 2})).start()
    capture.closes("ours")
    await capture.opens(("next", "ours"))
    await asyncio.sleep(0.5)
    assert not capture.done.done()
    capture.closes("next")
    assert await asyncio.wait_for(capture.done, 5) is False, "closing the window is no stop"
    assert not capture.har.exists(), "nothing was recorded"


@pytest.mark.parametrize("closed", [False, True])
async def test_an_attach_failure_warns_unless_the_tab_closed(tmp_path, capsys, closed):
    class Refusing(FakeChrome):
        async def call(self, method, params=None, session=None, timeout=0):
            if method == "Target.attachToTarget" and params["targetId"] == "second":
                if closed:
                    capture.closes("second")
                raise DevToolsError("refused")
            return await super().call(method, params, session, timeout)

    capture = await Capture(tmp_path, Refusing({"ours": 2, "second": 2})).start()
    await capture.opens(("second", None))
    await asyncio.gather(*capture.recording._tasks)
    assert not capture.done.done()
    await capture.ends()
    assert capsys.readouterr().out.count("could not be recorded") == (0 if closed else 1)


async def test_a_tab_closed_while_chrome_answers_ends_the_capture(tmp_path):
    chrome = FakeChrome({"ours": 2, "brief": 2})
    capture, plain = Capture(tmp_path, chrome), chrome.call

    async def call(method, params=None, session=None, timeout=0):
        if method == "Target.attachToTarget" and params["targetId"] == "brief":
            capture.closes("brief")
        return await plain(method, params, session)

    chrome.call = call
    await capture.start()
    await capture.opens(("brief", None))
    capture.closes("ours")
    await asyncio.wait_for(capture.done, 5)


async def test_a_stop_while_chrome_asks_opens_nothing(tmp_path):
    capture = await Capture(tmp_path, chrome := FakeChrome({"ours": 2}, slow_start=True)).start()
    assert await capture.ends() is True
    assert not chrome.calls and json.loads(capture.har.read_text(encoding="utf-8"))["log"]["entries"] == []


async def test_a_tab_that_loaded_first_is_kept_and_named(tmp_path, capsys):
    chrome = FakeChrome({"ours": 2, "popup": 3})
    plain = chrome.call

    async def loaded(method, params=None, session=None, timeout=0):
        if session == "s-popup" and method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "f", "url": "https://b.example/in?code=x", "mimeType": "text/html"}}}
        if method == "Page.getResourceContent":
            return {"content": "<p>hi"}
        return await plain(method, params, session)

    chrome.call = loaded
    capture = await Capture(tmp_path, chrome).start()
    await capture.opens(("popup", "ours"))
    await capture.ends()
    (entry,) = json.loads(capture.har.read_text(encoding="utf-8"))["log"]["entries"]
    assert entry["request"]["url"] == "https://b.example/in?code=x" and entry["response"]["content"]["text"] == "<p>hi"
    assert "not known" in entry["comment"]
    said = capsys.readouterr().out
    assert "b.example" in said and "code=x" not in said


async def test_redirects_late_headers_failures_and_messages_reach_the_har(tmp_path):
    recorder = Recorder(FakeChrome({}))
    await recorder.follow("s", "page", "https://a.example")

    def sent(number, url, **more):
        request = {"url": url, "method": "GET", "headers": {}}
        recorder.event("Network.requestWillBeSent", {"requestId": number, "request": request, "timestamp": 1.0, "wallTime": 1e9, **more}, "s")

    def headers(event, number, given):
        recorder.event(f"Network.{event}ExtraInfo", {"requestId": number, "headers": given}, "s")

    headers("requestWillBeSent", "1", {"Cookie": "a=1"})  # before the request it belongs to
    sent("1", "https://a.example/old")
    headers("responseReceived", "1", {"Set-Cookie": "b=2; Path=/\nc=3"})
    sent("1", "https://a.example/new", redirectResponse={"status": 302, "headers": {}})
    recorder.event("Network.responseReceived", {"requestId": "1", "response": {"status": 200, "headers": {}, "protocol": "h2"}}, "s")
    headers("requestWillBeSent", "1", {"Cookie": "a=1; b=2"})  # after the answer
    headers("responseReceived", "1", {"X": "y"})
    sent("2", "https://a.example/down")
    recorder.event("Network.loadingFailed", {"requestId": "2", "timestamp": 2.0, "errorText": "net::ERR_FAILED"}, "s")
    recorder.event("Network.webSocketCreated", {"requestId": "3", "url": "wss://a.example/ws"}, "s")
    recorder.event("Network.webSocketFrameReceived", {"requestId": "3", "timestamp": 3.0, "response": {"opcode": 1, "payloadData": "hi"}}, "s")
    recorder.event("Network.requestWillBeSent", {"requestId": "4", "request": {"url": "https://b.example"}}, "another tab's")
    recorder.save(tmp_path / "r.har")

    entries = {e["request"]["url"]: e for e in json.loads((tmp_path / "r.har").read_text(encoding="utf-8"))["log"]["entries"]}
    assert set(entries) == {"https://a.example/old", "https://a.example/new", "https://a.example/down", "wss://a.example/ws"}
    old, new = entries["https://a.example/old"], entries["https://a.example/new"]
    assert old["response"]["status"] == 302 and old["response"]["redirectURL"] == "https://a.example/new"
    assert [c["name"] for c in old["response"]["cookies"]] == ["b", "c"] and [c["name"] for c in old["request"]["cookies"]] == ["a"]
    assert [c["name"] for c in new["request"]["cookies"]] == ["a", "b"] and new["request"]["httpVersion"] == "HTTP/2"
    assert new["response"]["headers"] == [{"name": "X", "value": "y"}]
    assert entries["https://a.example/down"]["response"]["_failureText"] == "net::ERR_FAILED"
    assert entries["wss://a.example/ws"]["_webSocketMessages"][0]["data"] == "hi"


class Traffic:
    """Events of one or more sessions of the same page, and the HAR they make."""

    def __init__(self, chrome=None):
        self.recorder = Recorder(chrome or FakeChrome({}))

    async def follow(self, *sessions):
        for session in sessions:
            await self.recorder.follow(session, "page", "https://a.example")
        return self

    def __call__(self, event, number, session="s", **given):
        self.recorder.event(f"Network.{event}", {"requestId": number, "timestamp": 1.0, "wallTime": 1e9, **given}, session)

    def ask(self, number, url="https://a.example", session="s", **given):
        self("requestWillBeSent", number, session, request={"url": url, "method": "POST", "headers": {}, **given.pop("request", {})}, **given)

    async def entries(self, tmp_path):
        await self.recorder.settle()
        self.recorder.save(tmp_path / "r.har")
        return json.loads((tmp_path / "r.har").read_text(encoding="utf-8"))["log"]["entries"]


async def test_a_redirect_without_headers_of_its_own_does_not_take_the_next_ones(tmp_path):
    traffic = await Traffic().follow("s")
    traffic.ask("1", "https://a.example/old")
    traffic("requestWillBeSentExtraInfo", "1", headers={"Cookie": "next=1"})
    traffic.ask("1", "https://a.example/new", redirectResponse={"status": 307, "headers": {}}, redirectHasExtraInfo=False)
    old, new = await traffic.entries(tmp_path)
    assert old["request"]["cookies"] == [] and new["request"]["cookies"] == [{"name": "next", "value": "1"}]


async def test_every_cookie_reaches_the_har_whatever_its_neighbours_hold(tmp_path):
    traffic = await Traffic().follow("s")
    traffic.ask("1")
    traffic("requestWillBeSentExtraInfo", "1", headers={"Cookie": 'prefs={"theme":"dark"}; a[b]=1; bare; q="x y"; path=/x; sid=a=b=='})
    lines = ["sid=1; Path=/; Priority=High", "cf=2; Secure; Partitioned", 'prefs={"n":1}; Expires=Wed, 21 Oct 2026 07:28:00 GMT', "gone=; Max-Age=0"]
    traffic("responseReceivedExtraInfo", "1", statusCode=200, headers={"Set-Cookie": "\n".join(lines)})
    (entry,) = await traffic.entries(tmp_path)
    assert [(c["name"], c["value"]) for c in entry["request"]["cookies"]] == [
        ("prefs", '{"theme":"dark"}'), ("a[b]", "1"), ("q", '"x y"'), ("path", "/x"), ("sid", "a=b=="),
    ]  # fmt: skip
    assert [(c["name"], c["value"]) for c in entry["response"]["cookies"]] == [("sid", "1"), ("cf", "2"), ("prefs", '{"n":1}'), ("gone", "")]


async def test_an_answer_kept_from_the_page_has_its_status(tmp_path):
    traffic = await Traffic().follow("s")
    traffic.ask("1")
    traffic("responseReceivedExtraInfo", "1", statusCode=403, headers={"X": "y"})
    traffic("loadingFailed", "1", errorText="net::ERR_FAILED")
    traffic.ask("2")
    traffic("responseReceivedExtraInfo", "2", statusCode=304, headers={})
    traffic("responseReceived", "2", response={"status": 200, "headers": {"Content-Type": "application/json"}})
    blocked, cached = await traffic.entries(tmp_path)
    assert blocked["response"]["status"] == 403 and blocked["response"]["headers"] == [{"name": "X", "value": "y"}]
    assert cached["response"]["status"] == 200 and cached["response"]["headers"][0]["value"] == "application/json"


async def test_answers_still_coming_are_kept(tmp_path):
    chrome = FakeChrome({})

    async def call(method, params=None, session=None, timeout=0):
        return {"bufferedData": "aGk="} if method == "Network.streamResourceContent" and params["requestId"] == "2" else {}

    chrome.call = call
    traffic = await Traffic(chrome).follow("s")
    for number in ("1", "2"):
        traffic.ask(number)
        traffic("responseReceived", number, response={"status": 200, "headers": {}})
    traffic("eventSourceMessageReceived", "1", eventName="token", data="a\nb")
    events, stream = await traffic.entries(tmp_path)
    assert events["response"]["content"]["text"] == "event: token\ndata: a\ndata: b\n\n"
    assert stream["response"]["content"] == {"size": 2, "mimeType": "x-unknown", "text": "aGk=", "encoding": "base64"}


async def test_a_binary_body_is_said_to_be_base64(tmp_path):
    chrome = FakeChrome({})
    posted = {"1": {"postData": "/wA=", "base64Encoded": True}, "2": {"postData": "q=1", "base64Encoded": False}}

    async def call(method, params=None, session=None, timeout=0):
        return posted[params["requestId"]] if method == "Network.getRequestPostData" else {}

    chrome.call = call
    traffic = await Traffic(chrome).follow("s")
    for number in posted:
        traffic.ask(number, request={"hasPostData": True})
    upload, form = (entry["request"] for entry in await traffic.entries(tmp_path))
    assert upload["postData"] == {"mimeType": "", "text": "/wA=", "params": [], "encoding": "base64"} and upload["bodySize"] == 2
    assert form["postData"] == {"mimeType": "", "text": "q=1", "params": []} and form["bodySize"] == 3


@pytest.mark.parametrize("body", ["/wA", "!!!!", "é"])
async def test_invalid_base64_is_saved_as_text(tmp_path, body):
    chrome = FakeChrome({})

    async def call(method, params=None, session=None, timeout=0):
        if method == "Network.getRequestPostData":
            return {"postData": body, "base64Encoded": True}
        if method == "Network.getResponseBody":
            return {"body": body, "base64Encoded": True}
        return {}

    chrome.call = call
    traffic = await Traffic(chrome).follow("s")
    traffic.ask("1", request={"hasPostData": True})
    traffic("loadingFinished", "1")
    traffic.ask("2", request={"postData": "q=1"})
    entry, other = await traffic.entries(tmp_path)
    assert entry["request"]["postData"] == {"mimeType": "", "text": body, "params": []}
    assert entry["request"]["bodySize"] == len(body.encode())
    assert entry["response"]["content"] == {"size": len(body.encode()), "mimeType": "x-unknown", "text": body}
    assert other["request"]["postData"]["text"] == "q=1"


async def test_a_frame_in_a_process_of_its_own_keeps_its_document(tmp_path):
    chrome = FakeChrome({})

    async def call(method, params=None, session=None, timeout=0):
        return {"body": "é"} if (method, session) == ("Network.getResponseBody", "frame") else {}

    chrome.call = call
    traffic = await Traffic(chrome).follow("s", "frame")
    traffic.ask("1", session="s")
    traffic("responseReceived", "1", "frame", response={"status": 200, "headers": {}})
    traffic("loadingFinished", "1", "frame")
    (entry,) = await traffic.entries(tmp_path)
    assert entry["request"]["method"] == "POST" and entry["response"]["content"]["text"] == "é" and entry["response"]["content"]["size"] == 2


async def test_a_body_chrome_gives_in_pieces_and_the_time_of_a_message(tmp_path):
    traffic = await Traffic().follow("s")
    traffic.ask("1", request={"hasPostData": True, "postDataEntries": [{"bytes": "cT0="}, {"bytes": "MQ=="}]})
    traffic("webSocketCreated", "2", url="wss://a.example")
    traffic("webSocketWillSendHandshakeRequest", "2", request={"headers": {}})
    traffic("webSocketFrameSent", "2", timestamp=3.5, response={"opcode": 1, "payloadData": "hi"})
    sent, socket = await traffic.entries(tmp_path)
    assert sent["request"]["postData"]["text"] == "q=1"
    assert socket["_webSocketMessages"][0]["time"] == (1e9 + 2.5) * 1000


def test_ctrl_c_is_given_back_after_a_capture(tmp_path, monkeypatch):
    import signal

    from reverse_api.browser.manual import ManualBrowser

    before = signal.getsignal(signal.SIGINT)
    monkeypatch.setattr(ManualBrowser, "_record", lambda self, url: self.har_path.write_text("{}") and False)
    ManualBrowser("r1", "p", output_dir=str(tmp_path)).start()
    assert signal.getsignal(signal.SIGINT) is before


@pytest.fixture
def browsers(monkeypatch):
    chrome, chromium = MagicMock(), MagicMock()
    chrome.__enter__.return_value = "ws://x"
    monkeypatch.setattr(manual, "chrome_program", lambda: "chrome")
    monkeypatch.setattr(manual, "OwnChrome", lambda *args, **kwargs: chrome)
    monkeypatch.setitem(sys.modules, "reverse_api.browser.chromium", chromium)
    return chrome, chromium


@pytest.mark.parametrize("failure", [OSError("cannot launch"), RuntimeError("Chrome did not start"), DevToolsError("connection refused")])
def test_chromium_takes_over_when_chrome_cannot_start(tmp_path, browsers, monkeypatch, failure):
    chrome, chromium = browsers
    if isinstance(failure, DevToolsError):
        async def refuse(self, timeout):
            raise failure

        monkeypatch.setattr("reverse_api.browser.devtools.DevTools.open", refuse)
    else:
        chrome.__enter__.side_effect = failure
    browser = manual.ManualBrowser("r1", "jobs", str(tmp_path))
    chromium.record.return_value = False
    assert browser._record("https://a.example") is False
    chromium.record.assert_called_once_with("https://a.example", browser.har_path, browser._stop)


@pytest.mark.parametrize("missing", ["package", "browser"])
def test_without_chromium_the_first_error_is_shown(tmp_path, browsers, monkeypatch, missing):
    chrome, chromium = browsers
    chrome.__enter__.side_effect = OSError("cannot launch Chrome")
    if missing == "package":
        monkeypatch.setitem(sys.modules, "reverse_api.browser.chromium", None)
    else:
        chromium.record.side_effect = RuntimeError("no Chromium")
    with pytest.raises(OSError, match="cannot launch Chrome"):
        manual.ManualBrowser("r1", "jobs", str(tmp_path))._record(None)


@pytest.mark.parametrize("when", ["stopped", "recording", "users"])
def test_a_stop_or_an_error_in_a_capture_never_starts_another_browser(tmp_path, browsers, monkeypatch, when):
    chrome, chromium = browsers
    browser = manual.ManualBrowser("r1", "jobs", str(tmp_path), own_chrome=when == "users")
    monkeypatch.setattr(manual, "user_chrome_socket", lambda: "ws://x")

    async def fail(recording, *args, **kwargs):
        if when == "recording":
            recording.chrome = recording.recorder.chrome = FakeChrome({})
            recording.tabs["first"] = "s-first"
            await recording._follow("s-first", "first")
        elif when == "stopped":
            browser.stop()
        raise DevToolsError("lost connection")

    monkeypatch.setattr(WindowRecording, "record", fail)
    with pytest.raises(DevToolsError, match="lost connection"):
        browser._record(None)
    chromium.record.assert_not_called()


def test_a_chrome_that_cannot_start_leaves_nothing_behind(tmp_path, monkeypatch):
    monkeypatch.setenv("RAE_HOME", str(tmp_path))
    for _ in range(2):  # the second one finds the kept profile free again
        chrome = launch.OwnChrome(str(tmp_path / "missing"))
        with pytest.raises(OSError), chrome:
            pass
        assert chrome._spare is None and chrome._lock.closed


def test_a_capture_without_a_har_is_an_error(tmp_path, monkeypatch):
    from reverse_api.browser.manual import ManualBrowser

    monkeypatch.setattr(ManualBrowser, "_record", lambda self, url: False)
    monkeypatch.setattr("signal.signal", lambda *_: None)
    with pytest.raises(RuntimeError, match="before its traffic could be saved"):
        ManualBrowser("r1", "p", output_dir=str(tmp_path)).start()


def test_recorder_save_writes_private_har_file(tmp_path):
    import os
    import sys

    har_path = tmp_path / "recording.har"
    Recorder(MagicMock()).save(har_path)
    data = json.loads(har_path.read_text(encoding="utf-8"))
    assert data["log"]["version"] == "1.2"
    if sys.platform != "win32":
        assert (os.stat(har_path).st_mode & 0o777) == 0o600


async def test_a_lone_surrogate_is_saved_and_masked_as_its_json_escape(tmp_path):
    recorder, half = Recorder(FakeChrome({})), "caf\u00e9 \ud83d"
    await recorder.follow("s", "tab", "https://shop.example")
    recorder.event("Network.webSocketCreated", {"requestId": "1", "url": "wss://shop.example/live"}, "s")
    recorder.event("Network.webSocketFrameSent", {"requestId": "1", "timestamp": 1.0, "response": {"opcode": 1, "payloadData": half}}, "s")
    recorder.save(har := tmp_path / "recording.har")
    masked_file(har, masked := tmp_path / "masked.har", Masker(Vault(tmp_path / "vault", b"k" * 32)))
    for file in (har, masked):
        [entry] = json.loads(file.read_text(encoding="utf-8"))["log"]["entries"]
        assert [message["data"] for message in entry["_webSocketMessages"]] == [half]


def test_recorder_save_tightens_existing_file_permissions(tmp_path):
    import os
    import sys

    if sys.platform == "win32" or not hasattr(os, "fchmod"):
        pytest.skip("POSIX file mode bits and os.fchmod are required")

    har_path = tmp_path / "recording.har"
    har_path.write_text("old", encoding="utf-8")
    os.chmod(har_path, 0o644)

    Recorder(MagicMock()).save(har_path)

    data = json.loads(har_path.read_text(encoding="utf-8"))
    assert data["log"]["version"] == "1.2"
    assert (os.stat(har_path).st_mode & 0o777) == 0o600


def test_recorder_save_rejects_symlink_without_modifying_target(tmp_path):
    import os
    import sys

    if sys.platform == "win32" or not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("POSIX O_NOFOLLOW is required")

    target = tmp_path / "target.har"
    target.write_text("keep", encoding="utf-8")
    link = tmp_path / "recording.har"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks are not permitted in this environment")

    with pytest.raises(OSError):
        Recorder(MagicMock()).save(link)

    assert target.read_text(encoding="utf-8") == "keep"


def test_the_messages_of_chrome_have_a_limit_no_capture_reaches():
    from reverse_api.browser import devtools
    from reverse_api.browser.har import _BUFFERS

    assert 2 * max(_BUFFERS.values()) < devtools.MAX_MESSAGE < 1 << 31


async def test_devtools_opens_its_connection_with_that_limit(monkeypatch):
    from reverse_api.browser import devtools

    asked = {}

    async def connect(_http, _url, **options):
        asked.update(options)
        raise devtools.aiohttp.ClientError("stop")

    monkeypatch.setattr(devtools.aiohttp.ClientSession, "ws_connect", connect)
    chrome = devtools.DevTools("ws://127.0.0.1:1", lambda *_: None)
    with pytest.raises(devtools.DevToolsError):
        await chrome.open(timeout=1.0)
    await chrome.close()
    assert asked == {"max_msg_size": devtools.MAX_MESSAGE}


async def test_a_very_large_message_does_not_end_the_capture():
    from aiohttp import web

    from reverse_api.browser.devtools import DevTools

    async def chrome(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        await socket.send_json({"method": "large", "params": {"data": "a" * (5 << 20)}})  # above the usual limit of 4 MiB
        await socket.send_json({"method": "after"})
        await socket.receive()
        return socket

    app, seen, last = web.Application(), [], asyncio.Event()
    app.router.add_get("/", chrome)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()

    def event(method, params, session):
        seen.append(method)
        if method == "after":
            last.set()

    client = DevTools(f"ws://127.0.0.1:{runner.addresses[0][1]}/", event)
    try:
        await client.open(timeout=5.0)
        await asyncio.wait_for(last.wait(), 10)
        assert (seen, client.failure) == (["large", "after"], None)
    finally:
        await client.close()
        await runner.cleanup()


async def test_an_answer_that_could_not_be_read_is_told(tmp_path, capsys):
    class Forgetful(FakeChrome):
        async def call(self, method, params=None, session=None, timeout=0):
            if method == "Network.getResponseBody" and params["requestId"] == "lost":
                raise DevToolsError("No resource with given identifier found")
            return {"body": "[]"} if method == "Network.getResponseBody" else await super().call(method, params, session, timeout)

    recorder = Recorder(Forgetful({}))
    await recorder.follow("s", "tab", "https://shop.example")
    for name in ("lost", "read"):
        request = {"url": f"https://shop.example/{name}", "method": "GET", "headers": {}}
        recorder.event("Network.requestWillBeSent", {"requestId": name, "request": request, "type": "XHR", "wallTime": 1.0, "timestamp": 1.0}, "s")
        recorder.event("Network.responseReceived", {"requestId": name, "response": {"status": 200, "headers": {}}, "type": "XHR"}, "s")
        recorder.event("Network.loadingFinished", {"requestId": name, "timestamp": 2.0, "encodedDataLength": 40}, "s")
    await recorder.settle()
    assert recorder.unread() == 1
    recorder.save(tmp_path / "r.har")
    entries = json.loads((tmp_path / "r.har").read_text())["log"]["entries"]
    assert ["could not read" in entry.get("comment", "") for entry in entries] == [True, False]


@pytest.mark.parametrize("closed", [False, True])
async def test_a_later_tab_that_cannot_be_recorded_is_told(capsys, closed):
    recording = WindowRecording("ws://x", own_chrome=False)

    class Refusing(FakeChrome):
        async def call(self, method, params=None, session=None, timeout=0):
            if method == "Network.enable" and session == "s-second":
                raise DevToolsError("refused")
            return await super().call(method, params, session, timeout)

    recording.chrome = recording.recorder.chrome = Refusing({})
    for name in ("first", "second"):
        info = {"targetId": name, "type": "page", "url": "about:blank"}
        recording._event("Target.attachedToTarget", {"targetInfo": info, "sessionId": f"s-{name}", "waitingForDebugger": True}, None)
        followed = recording._following[name]
        if name == "second" and closed:
            recording._event("Target.targetDestroyed", {"targetId": name}, None)
        await followed
    assert ("could not be recorded" in capsys.readouterr().out) == (not closed)


@pytest.mark.parametrize("in_session", [False, True])
def test_what_a_capture_lacks_goes_to_the_session_or_the_terminal(monkeypatch, capsys, in_session):
    from reverse_api.repl import ledger

    session = MagicMock()
    monkeypatch.setattr(ledger, "_bridge", session if in_session else None)
    ledger.warn("part of the traffic could not be read")
    assert session.report.called == in_session and ("part of" in capsys.readouterr().out) != in_session
