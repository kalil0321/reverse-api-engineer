"""Stands between chrome-devtools-mcp and the user's Chrome, so that rae can act there too on the one connection the user accepts.

What the tool and Chrome say to each other passes through as it is, but for the tabs the tool opens: they open in rae's
group, behind the others, and come to the front with their page. rae's own commands and their answers stay here.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import json
import secrets
import shutil
import tempfile
import threading
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from .devtools import MAX_MESSAGE, DevToolsError, DevToolsTimeout
from .working_tab import WorkingTabs

_OWN = 1 << 30
"""The first number of rae's own commands: the tool counts from one."""
_TOOL_WAITS = 61.0
"""A tool call gives up after a minute, but the connection it asked for goes on and holds back the next one."""
_WATCH = 30.0
_GOODBYE = 6.0


class Relay:
    """Runs in a thread of its own, for as long as the run."""

    def __init__(self, chrome: Callable[[], str]) -> None:
        """``chrome`` gives the WebSocket address of the user's Chrome."""
        self._chrome = chrome
        self._path = "/" + secrets.token_urlsafe(24)
        self._folder: Path | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._over: asyncio.Event | None = None
        self._started = threading.Event()
        self._thread = threading.Thread(target=lambda: asyncio.run(self._serve()), name="rae-chrome-relay", daemon=True)
        self._accepting: asyncio.Task[aiohttp.ClientWebSocketResponse] | None = None
        self._links: set[asyncio.Task[Any]] = set()

    def start(self) -> Path | None:
        """The folder to give the tool as Chrome's: like Chrome's own, its file says where to connect, and only its user
        can read it. None when the relay cannot start."""
        if self._thread.ident is None:
            self._thread.start()
            atexit.register(self.stop)
        self._started.wait(5.0)
        return self._folder

    def stop(self) -> None:
        atexit.unregister(self.stop)
        if self._loop and self._over and self._thread.is_alive():
            with contextlib.suppress(RuntimeError):  # its loop has just ended
                self._loop.call_soon_threadsafe(self._over.set)
            self._thread.join(_GOODBYE)
        if self._folder:
            shutil.rmtree(self._folder, ignore_errors=True)

    async def _serve(self) -> None:
        self._loop, self._over = asyncio.get_running_loop(), asyncio.Event()
        app = web.Application()
        app.router.add_get(self._path, self._tool)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=1.0)
        try:
            async with aiohttp.ClientSession() as self._http:
                await runner.setup()
                site = web.TCPSite(runner, "127.0.0.1", 0)
                await site.start()
                folder = Path(tempfile.mkdtemp(prefix="rae-chrome-"))
                (folder / "DevToolsActivePort").write_text(f"{runner.addresses[0][1]}\n{self._path}", encoding="utf-8")
                self._folder = folder
                self._started.set()
                await self._over.wait()
                if self._links:
                    await asyncio.wait(self._links, timeout=_GOODBYE - 1)
                if self._accepting:
                    self._accepting.cancel()
        except OSError:
            pass
        finally:
            self._started.set()
            await runner.cleanup()

    async def _tool(self, request: web.Request) -> web.StreamResponse:
        assert self._over
        if self._accepting is None:
            self._accepting = asyncio.create_task(self._connect())
        await asyncio.wait({self._accepting}, timeout=_TOOL_WAITS)
        if self._accepting is None or not self._accepting.done() or request.transport is None:
            return web.Response(status=504)  # the user's answer is for the tool's next try
        accepted, self._accepting = self._accepting, None
        try:
            chrome = accepted.result()
        except aiohttp.WSServerHandshakeError as error:  # 403: the user declined
            return web.Response(status=error.status)
        except (aiohttp.ClientError, OSError, ValueError, KeyError):
            return web.Response(status=503)
        tool = web.WebSocketResponse(max_msg_size=MAX_MESSAGE, compress=False)
        await tool.prepare(request)
        link = Link(chrome, tool)
        serving = asyncio.create_task(link.serve(self._over))
        self._links.add(serving)
        try:
            await serving
        finally:
            self._links.discard(serving)
        return tool

    async def _connect(self) -> aiohttp.ClientWebSocketResponse:
        address = await asyncio.to_thread(self._chrome)
        return await self._http.ws_connect(address, max_msg_size=MAX_MESSAGE)


class Link:
    """One connection of the tool to Chrome, and rae's own part in it."""

    def __init__(self, chrome: aiohttp.ClientWebSocketResponse, tool: web.WebSocketResponse) -> None:
        self._chrome, self._to_tool = chrome, tool
        self._last_id = _OWN
        self._waiting: dict[int, tuple[str, asyncio.Future[dict[str, Any]]]] = {}
        """The session and the answer to come of each of rae's own commands."""
        self._browser = ""
        """rae's own session with the browser: what happens in it is not told to the tool."""
        self._own: set[str] = set()
        self._opening: dict[Any, bool] = {}
        """The tabs the tool waits for, and whether each has to come to the front."""
        self._tasks: set[asyncio.Task[Any]] = set()
        self._over = False
        self._tabs = WorkingTabs(self)

    async def serve(self, over: asyncio.Event) -> None:
        """Until either side goes, or ``over``."""
        await self._own_session()
        # Before the tool's first tab, which waits for it; and never cut short, or Chrome would keep the extension.
        arriving = asyncio.create_task(self._tabs.arrive() if self._browser else asyncio.sleep(0))
        reading, asking = asyncio.create_task(self._read()), asyncio.create_task(self._forward())
        ending, watching = asyncio.create_task(over.wait()), asyncio.create_task(self._watch())
        try:
            await asyncio.wait({reading, asking, ending, watching}, return_when=asyncio.FIRST_COMPLETED)
            self._over = True
            for task in (asking, *self._tasks):
                task.cancel()
            await asyncio.gather(asking, *self._tasks, return_exceptions=True)
            if self._browser and not reading.done() and not watching.done():
                with contextlib.suppress(DevToolsError, TimeoutError):
                    async with asyncio.timeout(_GOODBYE - 2):
                        await self._tabs.leave()
        finally:
            every = (arriving, reading, asking, ending, watching)
            for task in every:
                task.cancel()
            await asyncio.gather(*every, return_exceptions=True)
            await self._to_tool.close()
            await self._chrome.close()

    async def _own_session(self) -> None:
        """Before the tool's first command, so that it hears nothing of it."""
        await self._chrome.send_json({"id": _OWN, "method": "Target.attachToBrowserTarget"})
        async for received in self._chrome:
            message = json.loads(received.data)
            if message.get("id") == _OWN:
                self._browser = (message.get("result") or {}).get("sessionId", "")
                self._own = {self._browser} if self._browser else set()
                return

    async def _watch(self) -> None:
        """Ends when Chrome no longer answers: a network that drops says nothing, and the tool only hears from the relay."""
        while True:
            await asyncio.sleep(_WATCH)
            try:
                await self.call("Browser.getVersion", timeout=_WATCH)
            except DevToolsTimeout:
                return
            except DevToolsError:
                continue

    async def _forward(self) -> None:
        async for received in self._to_tool:
            if received.type is not aiohttp.WSMsgType.TEXT:
                continue
            if '"Target.createTarget"' in received.data and self._browser:
                message = json.loads(received.data)
                if message.get("method") == "Target.createTarget":
                    await self._open_tab(message)
                    continue
            await self._chrome.send_str(received.data)

    async def _open_tab(self, message: dict[str, Any]) -> None:
        given = message.setdefault("params", {})
        to_front = not given.get("background")
        if given.get("newWindow") or given.get("browserContextId"):  # a window of its own, with no other tab to stay on
            self._opening[message["id"]] = False
        elif _is_blank(given) and (target := await self._tabs.open()):
            await self._to_tool.send_json({"id": message["id"], "result": {"targetId": target}})
            self._do(self._tabs.opened(target, to_front=to_front))
            return
        else:
            given["background"] = True
            self._opening[message["id"]] = to_front
        await self._chrome.send_json(message)

    async def _read(self) -> None:
        async for received in self._chrome:
            if received.type is not aiohttp.WSMsgType.TEXT:
                continue
            message = json.loads(received.data)
            number, session = message.get("id"), message.get("sessionId")
            if isinstance(number, int) and number >= _OWN:
                self._answer(message)
            elif session in self._own:
                self._heard(message["method"], message.get("params") or {}, session)
            else:
                with contextlib.suppress(ConnectionError):  # the tool is gone, and rae still has to leave
                    await self._to_tool.send_str(received.data)
                self._notice(message)

    def _notice(self, message: dict[str, Any]) -> None:
        params = message.get("params") or {}
        info = params.get("targetInfo") or {}
        if message.get("id") in self._opening:
            to_front = self._opening.pop(message["id"])
            if target := (message.get("result") or {}).get("targetId"):
                self._do(self._tabs.opened(target, to_front=to_front))
        elif message.get("method") == "Target.targetCreated" and info.get("type") == "page":
            if info.get("openerId") in self._tabs and info["targetId"] not in self._tabs:
                self._do(self._tabs.opened(info["targetId"], to_front=False))

    def _heard(self, method: str, params: dict[str, Any], session: str) -> None:
        if method == "Target.detachedFromTarget":  # Chrome does not answer what was asked there
            self._own.discard(params["sessionId"])
            for asked_in, answer in self._waiting.values():
                if asked_in == params["sessionId"] and not answer.done():
                    answer.set_exception(DevToolsError("its target is gone"))
        self._tabs.event(method, params, session)

    def _answer(self, message: dict[str, Any]) -> None:
        _, answer = self._waiting.get(message["id"], ("", None))
        if answer is None or answer.done():
            return
        if "error" in message:
            answer.set_exception(DevToolsError(message["error"].get("message") or "refused"))
        else:
            answer.set_result(message.get("result") or {})

    def _do(self, work: Coroutine[Any, Any, None]) -> None:
        """What rae shows is never a reason for the run to stop."""
        if not self._browser or self._over:
            work.close()
            return
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            task.exception()

    async def call(
        self, method: str, params: dict[str, Any] | None = None, session: str | None = None, timeout: float = 10.0
    ) -> dict[str, Any]:
        """A command of rae's own, to the browser or to one of rae's own sessions."""
        self._last_id += 1
        number, session = self._last_id, session or self._browser
        answer: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._waiting[number] = (session, answer)
        try:
            await self._chrome.send_json({"id": number, "method": method, "params": params or {}, "sessionId": session})
            async with asyncio.timeout(timeout):  # wait_for, before Python 3.12, goes on when it is cancelled as the answer comes
                return await answer
        except TimeoutError as error:
            raise DevToolsTimeout(f"{method}: no answer") from error
        except (aiohttp.ClientError, ConnectionError) as error:
            raise DevToolsError(f"{method}: {error or 'no answer'}") from error
        finally:
            self._waiting.pop(number, None)

    async def attach(self, target: str) -> str:
        session = str((await self.call("Target.attachToTarget", {"targetId": target, "flatten": True}))["sessionId"])
        self._own.add(session)
        return session

    def holds(self, session: str) -> bool:
        return session in self._own


def _is_blank(given: dict[str, Any]) -> bool:
    return given.get("url") in ("", "about:blank")
