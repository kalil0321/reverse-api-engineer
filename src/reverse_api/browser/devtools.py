"""A connection to a running Chrome, over its DevTools protocol."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import aiohttp


class DevToolsError(Exception):
    """Chrome refused a command, or the connection to it is gone."""


class DevToolsTimeout(DevToolsError):
    """Chrome has not answered yet: what was asked may still happen."""


# A larger message closes the connection. Chrome keeps no answer near this size (the buffers har.py gives it).
MAX_MESSAGE = 1 << 30


class DevTools:
    """Sends commands and hands each event to ``on_event(method, params, session)``."""

    def __init__(self, url: str, on_event: Callable[[str, dict[str, Any], str | None], None]) -> None:
        self.url = url
        self.on_event = on_event
        self.closed = asyncio.Event()
        self.failure: BaseException | None = None
        """What kept part of the traffic out: an event that could not be handled, or a broken connection."""
        self._http: aiohttp.ClientSession | None = None
        self._reader: asyncio.Task[None] | None = None
        self._last_id = 0
        self._waiting: dict[int, asyncio.Future[dict[str, Any]]] = {}

    async def open(self, timeout: float) -> None:
        """``timeout`` covers the time the user takes to accept, when Chrome asks."""
        self._http = aiohttp.ClientSession()
        try:
            self._socket = await asyncio.wait_for(self._http.ws_connect(self.url, max_msg_size=MAX_MESSAGE), timeout)
        except TimeoutError as error:
            raise DevToolsError("Chrome did not accept the connection") from error
        except aiohttp.ClientError as error:
            raise DevToolsError(f"Chrome refused the connection: {error}") from error
        self._reader = asyncio.create_task(self._read())

    async def close(self) -> None:
        if self._reader:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
        if self._http:
            await self._http.close()

    async def call(
        self, method: str, params: dict[str, Any] | None = None, session: str | None = None, timeout: float | None = 15.0
    ) -> dict[str, Any]:
        if self.closed.is_set():
            raise DevToolsError("Chrome is closed")
        self._last_id += 1
        number = self._last_id
        answer = self._waiting[number] = asyncio.get_running_loop().create_future()
        message = {"id": number, "method": method, "params": params or {}, **({"sessionId": session} if session else {})}
        try:
            await self._socket.send_str(json.dumps(message))
            return await asyncio.wait_for(answer, timeout)
        except TimeoutError as error:
            raise DevToolsTimeout(f"{method}: no answer") from error
        except (aiohttp.ClientError, ConnectionError) as error:
            raise DevToolsError(f"{method}: {error or 'no answer'}") from error
        finally:
            self._waiting.pop(number, None)

    async def _read(self) -> None:
        try:
            async for received in self._socket:
                if received.type == aiohttp.WSMsgType.ERROR:
                    self.failure = self._socket.exception() or DevToolsError("the connection to Chrome broke")
                if received.type != aiohttp.WSMsgType.TEXT:
                    continue
                message = json.loads(received.data)
                if "id" not in message:
                    try:
                        self.on_event(message["method"], message.get("params") or {}, message.get("sessionId"))
                    except Exception as error:  # one odd event must not end the capture
                        self.failure = self.failure or error
                elif (answer := self._waiting.get(message["id"])) and not answer.done():
                    if "error" in message:
                        answer.set_exception(DevToolsError(message["error"].get("message") or "refused"))
                    else:
                        answer.set_result(message.get("result") or {})
        finally:
            self.closed.set()
            for answer in self._waiting.values():
                if not answer.done():
                    answer.set_exception(DevToolsError("Chrome is closed"))
