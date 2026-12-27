"""Records what the user browses in Chrome: a window rae opens in the user's own, or every window of rae's."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..repl.ledger import warn
from .address import typed_address
from .devtools import DevTools, DevToolsError, DevToolsTimeout
from .har import Recorder
from .start import start_page

_RELATED = [{"type": "service_worker", "exclude": True}, {"type": "shared_worker", "exclude": True}, {}]
"""The workers a site shares between tabs would tell of the user's other windows."""


class WindowRecording:
    """``own_chrome`` is the user's Chrome: only the window opened here, its new tabs and its popups are attached to."""

    def __init__(self, url: str, *, own_chrome: bool, prompt: str = "") -> None:
        self.own_chrome = own_chrome
        self.prompt = prompt
        self.chrome = DevTools(url, self._event)
        self.recorder = Recorder(self.chrome)
        self.windows: set[int] = set()
        """The window opened here and those its tabs opened. Unused with rae's own Chrome, where every window counts."""
        self.tabs: dict[str, str | None] = {}
        """The recorded tabs still open, with their session once attached."""
        self._recorded: set[str] = set()
        self._restored: set[str] = set()
        self._gone: set[str] = set()
        self._arriving = 0
        self._one_by_one = asyncio.Lock()  # a popup's own popup is judged after it
        self._last_check = 0.0
        self._pages: dict[str, str] = {}
        self._tasks: set[asyncio.Task[bool]] = set()
        self._following: dict[str, asyncio.Task[bool]] = {}
        self._recording: set[str] = set()
        """The sessions of the tabs whose traffic Chrome reports."""
        self.started = False

    async def record(self, start_url: str | None, har: Path, stop: threading.Event, *, accept_within: float = 15.0) -> bool:
        """Until the window is closed, or ``stop`` is set, which it tells by its result. Writes the HAR either way,
        unless the browser went before it recorded anything. Without a ``start_url``, a page asks where to go."""
        stopped = False
        starting = asyncio.create_task(self._start(start_url, accept_within))
        try:
            while not starting.done() and not stop.is_set():
                await asyncio.wait({starting}, timeout=0.1)
            if starting.done():
                await starting
                stopped = await self._browsed(stop)
            else:
                stopped = not self.chrome.closed.is_set()
            await self.recorder.settle()
            if starting.done():
                await self._close()
        finally:
            await self._end(starting)
            if self.recorder.exchanges or stopped:
                self.recorder.save(har)
        if missing := self.recorder.unread():
            warn(f"{missing} answer{'s' if missing > 1 else ''} could not be read, only that {'they' if missing > 1 else 'it'} came")
        if self.chrome.failure:
            warn(f"part of the traffic could not be read: {self.chrome.failure}")
        return stopped

    async def _start(self, start_url: str | None, accept_within: float) -> None:
        await self.chrome.open(accept_within)
        await self._open(start_url)

    async def _browsed(self, stop: threading.Event) -> bool:
        """Until the recorded tabs are closed, or ``stop``, which it tells by its result."""
        checked, empty_since = 0.0, None
        while not stop.is_set() and not self.chrome.closed.is_set():
            now = time.monotonic()
            if self.tabs or self._arriving:
                empty_since = None
            elif empty_since is None:
                empty_since = now
            elif now - empty_since > 0.3:  # a tab opened by the one just closed is told of a moment later
                return False
            if self.own_chrome and now - checked > 0.5:
                await self._let_go()
                checked = time.monotonic()
            await asyncio.sleep(0.1)
        return not self.chrome.closed.is_set()

    async def _end(self, starting: asyncio.Task[None]) -> None:
        for task in (starting, *self._tasks):
            task.cancel()
        await asyncio.gather(starting, *self._tasks, return_exceptions=True)
        await self.chrome.close()

    async def _open(self, start_url: str | None) -> None:
        await self.chrome.call("Target.setDiscoverTargets", {"discover": True})
        if self.own_chrome:
            target = await self._new_window()
            self._recorded.add(target)
            try:
                window = await self._window(target)
                if window is None:
                    raise DevToolsError("Chrome opened no window")
                self.windows.add(window)
                await self._attach(target)
                await self._ready(self.tabs.get(target))
            except BaseException:  # a stop included: no empty window is left behind
                if not self.windows or await self._ours(target):
                    await asyncio.shield(self._close_tab(target))
                raise
        else:
            await self.chrome.call(
                "Target.setAutoAttach",
                {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True, "filter": [{"type": "page"}]},
            )
            target = await self._empty_tab()
            session = self.tabs[target]
            if following := self._following.get(target):
                await following
            if session not in self._recording and target not in self._gone:
                raise DevToolsError("Chrome did not let rae record its tab")
            await self._ready(self.tabs.get(target))
        if session := self.tabs.get(target):  # else the user closed it already, and maybe went on in another
            # Not awaited: a slow page, or one the user leaves at once for another, is no reason to stop.
            self._do(self._navigate(start_url, session) if start_url else self._ask_where(session))

    async def _empty_tab(self) -> str:
        """The tab rae's own Chrome opens on. The tabs of an earlier time can come before it, or in its place."""
        asked, tenth, last = False, 0, 100
        while True:
            for tab, session in self.tabs.items():
                if session and self._pages.get(tab) in ("", "about:blank"):
                    return tab
            if tenth >= 20 and (self.tabs or self._restored) and not asked:
                asked, last = True, tenth + 80
                await self.chrome.call("Target.createTarget", {"url": "about:blank"})
            if tenth == last:
                raise DevToolsError("Chrome opened no tab")
            await asyncio.sleep(0.1)
            tenth += 1

    async def _ask_where(self, session: str) -> None:
        """Shows the start page, again after an address Chrome refuses, until the user goes somewhere."""
        await self.chrome.call("Page.bringToFront", {}, session)  # the keyboard goes to the page, not to the address bar
        typed, slow = None, False
        while True:
            # Its answer is what was typed there. It fails when the user went elsewhere by the address bar.
            asked = {"expression": start_page(self.prompt, typed, shown=slow), "awaitPromise": True, "returnByValue": True}
            typed = ((await self.chrome.call("Runtime.evaluate", asked, session, timeout=None)).get("result") or {}).get("value")
            if not isinstance(typed, str) or (goes := await self._navigate(typed_address(typed), session)):
                return
            slow = goes is None

    async def _navigate(self, url: str, session: str) -> bool | None:
        """Whether the tab goes there. None when the page is slow to answer: it can still come."""
        try:
            return not (await self.chrome.call("Page.navigate", {"url": url}, session)).get("errorText")
        except DevToolsTimeout:
            return None
        except DevToolsError:
            return False

    async def _ready(self, session: str | None) -> None:
        """Waits for a new, empty tab to be idle: sent to a page before that, Chrome can leave out its first requests."""
        if session is None:
            return  # the tab is gone
        idle = "new Promise(done => requestIdleCallback(() => done(), {timeout: 1000}))"
        try:
            await self.chrome.call("Runtime.evaluate", {"expression": idle, "awaitPromise": True}, session, timeout=3.0)
        except DevToolsError:
            pass  # it is opened all the same

    async def _new_window(self) -> str:
        opening = asyncio.ensure_future(self.chrome.call("Target.createTarget", {"url": "about:blank", "newWindow": True}))
        try:
            return str((await asyncio.shield(opening))["targetId"])
        except asyncio.CancelledError:  # Chrome opens it all the same
            await self._close_tab((await opening)["targetId"])
            raise

    async def _attach(self, target: str) -> None:
        if self.tabs.get(target) or target in self._gone:
            return
        self._recorded.add(target)
        try:
            session = (await self.chrome.call("Target.attachToTarget", {"targetId": target, "flatten": True}))["sessionId"]
        except DevToolsError:
            self._recorded.discard(target)
            await self._warn_unrecorded(target)
            raise
        if target in self._gone:  # closed while Chrome answered
            return
        if self.own_chrome and not await self._ours(target):  # moved while Chrome answered
            self._recorded.discard(target)
            await self._leave(target, session)
            return
        self.tabs[target] = session
        await self._follow(session, target, late=True)

    async def _warn_unrecorded(self, page: str, session: str | None = None) -> None:
        if not self.started:
            return  # the first tab's failure ends the capture
        await asyncio.sleep(0.5)  # Chrome may still be reporting that the tab closed
        if page not in self._gone and session == self.tabs.get(page) and not self.chrome.closed.is_set():
            warn("a tab could not be recorded in full: close it and open it again")

    async def _follow(self, session: str | None, page: str, *, late: bool = False) -> None:
        """Records a tab, or a frame or worker in it, and lets it go on when Chrome held it for that."""
        if session is None:
            return
        related = {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True, "filter": _RELATED}
        # Sent together, in this order: a page Chrome holds answers none of them before the last.
        try:
            await asyncio.gather(
                self.recorder.follow(session, page, self._pages.get(page, "")),
                self.chrome.call("Target.setAutoAttach", related, session),
                self.chrome.call("Runtime.runIfWaitingForDebugger", {}, session),
            )
        except DevToolsError:
            await self._warn_unrecorded(page, session)
            raise
        if session == self.tabs.get(page):
            self._recording.add(session)
            self.started = True
        if late and (missed := await self.recorder.add_loaded_document(session)):
            # Not reloaded here: that could break a sign-in under way in it.
            print(f"a tab loaded before rae could follow it, reload it to record all of it: {urlsplit(missed).hostname}")

    async def _window(self, target: str, tries: int = 10) -> int | None:
        for attempt in range(tries):
            if target in self._gone:
                return None
            try:
                return int((await self.chrome.call("Browser.getWindowForTarget", {"targetId": target}))["windowId"])
            except DevToolsError:
                if attempt + 1 < tries:
                    await asyncio.sleep(0.05)  # not in a window yet
        return None

    async def _ours(self, target: str) -> bool:
        """Whether a tab is in a recorded window: the one rae opened, or one a recorded tab opened."""
        return await self._window(target) in self.windows

    async def _open_pages(self) -> set[str]:
        return {t["targetId"] for t in (await self.chrome.call("Target.getTargets"))["targetInfos"] if t["type"] == "page"}

    async def _arrives_in_ours(self, target: str, opener: str | None) -> bool:
        """The same for a new tab. A popup's window becomes a recorded one, unless it holds another tab, the user's
        or one they moved there: Chrome can send a popup's new tab to any window."""
        window = await self._window(target, tries=100)  # a busy machine is slow to show it
        if window is None or window in self.windows:
            return window is not None
        if opener not in self._recorded or (opener in self.tabs and not await self._ours(opener)):
            return False
        pages = await self._open_pages() - {target}
        windows = dict(zip(pages, await asyncio.gather(*map(self._window, pages)), strict=True))
        unplaced = {page for page, its in windows.items() if its is None}
        # One that cannot be placed could be in that window, unless it was only being closed.
        if window in windows.values() or (unplaced and unplaced & await self._open_pages()):
            return False
        self.windows.add(window)
        return True

    async def _adopt(self, target: str, opener: str | None) -> None:
        """Attaches to a new tab of the user's Chrome once it is known to be in a recorded window."""
        try:
            async with self._one_by_one:
                if not await self._arrives_in_ours(target, opener):
                    return
                self._recorded.add(target)
            await self._attach(target)
        finally:
            self._arriving -= 1

    async def _let_go(self) -> None:
        """Stops recording the tabs the user has moved to another of their windows, and leaves them open."""
        since, self._last_check = self._last_check, time.time()
        for target, session in list(self.tabs.items()):
            if not await self._ours(target) and target not in self._gone:
                self.recorder.forget(target, since)
                self.tabs.pop(target, None)
                self._recorded.discard(target)
                with contextlib.suppress(DevToolsError):
                    await self._leave(target, session)
                print("a tab moved to another window is no longer recorded")

    async def _leave(self, target: str, session: str | None) -> None:
        await self.chrome.call("Target.detachFromTarget", {"sessionId": session})

    async def _close(self) -> None:
        """The recorded windows, or all of rae's own Chrome, which then saves its profile."""
        if self.own_chrome:
            await self._let_go()
            for target in list(self.tabs):
                if await self._ours(target):
                    await self._close_tab(target)
            await self._let_go()  # what was moved meanwhile
            return
        try:
            await self.chrome.call("Browser.close", timeout=3.0)
        except DevToolsError:
            pass  # already closed

    async def _close_tab(self, target: str) -> None:
        try:
            await self.chrome.call("Target.closeTarget", {"targetId": target}, timeout=3.0)
        except DevToolsError:
            pass  # already closed

    def _do(self, work: Any) -> asyncio.Task[bool]:
        """Runs it meanwhile. The task tells whether Chrome did all of it."""

        async def quietly() -> bool:
            try:
                await work
            except DevToolsError:
                return False  # the tab went away meanwhile
            return True

        task = asyncio.create_task(quietly())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _event(self, method: str, given: dict[str, Any], session: str | None) -> None:
        # Chrome may announce a restored tab at startup and attach it after recording begins.
        if not self.own_chrome and not self.started and not session and method in ("Target.targetCreated", "Target.attachedToTarget"):
            info = given["targetInfo"]
            if info["type"] == "page" and info["url"] not in ("", "about:blank"):
                self._restored.add(info["targetId"])

        if method.startswith("Network.") and session:
            self.recorder.event(method, given, session)
        elif method == "Target.attachedToTarget":
            info = given["targetInfo"]
            if session:  # a frame or a worker of a recorded tab
                page = self.recorder.page_of(session)
                if page:
                    self._do(self._follow(given["sessionId"], page))
            elif not self.own_chrome:
                target, attached = info["targetId"], given["sessionId"]
                if target in self._restored:
                    if given.get("waitingForDebugger"):
                        self._do(self.chrome.call("Runtime.runIfWaitingForDebugger", {}, attached))
                    return
                self.tabs[target] = attached
                self._pages[target] = info["url"]
                late = self.started and not given.get("waitingForDebugger")
                self._following[target] = self._do(self._follow(attached, target, late=late))
        elif method == "Target.targetCreated" and self.own_chrome and self.windows:
            info = given["targetInfo"]
            if info["type"] == "page" and info["targetId"] not in self._recorded:
                self._arriving += 1
                self._do(self._adopt(info["targetId"], info.get("openerId")))
        elif method == "Target.targetInfoChanged":
            info = given["targetInfo"]
            if info["targetId"] in self.tabs:
                self._pages[info["targetId"]] = info["url"]
                self.recorder.page_at(info["targetId"], info["url"])
        elif method == "Target.targetDestroyed":
            self._gone.add(given["targetId"])
            self._following.pop(given["targetId"], None)
            if ended := self.tabs.pop(given["targetId"], None):
                self._recording.discard(ended)
