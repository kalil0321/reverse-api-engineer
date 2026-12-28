"""What tells the user which tabs of their Chrome rae works in: a label over the page, and a group in the tab strip."""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .devtools import DevToolsError

if TYPE_CHECKING:
    from .relay import Link

LABEL = Path(__file__).with_name("working_tab.js")
EXTENSION = Path(__file__).with_name("extension")
"""Only an extension can group tabs. This one is in Chrome for the time of a run, and cannot read the pages or their addresses."""

_WORKER = "rae-tabs.js"
_LEAVE = "document.dispatchEvent(new Event('rae-leaves')); document.querySelector('html > rae-is-working')?.remove()"
_PATIENCE = 2.0
"""Seconds a page has to show something once its site has answered."""


class WorkingTabs:
    def __init__(self, link: Link) -> None:
        self._link = link
        self._sessions: dict[str, str] = {}
        """rae's own session in each tab."""
        self._answered: dict[str, asyncio.Event] = {}
        self._drawn: dict[str, asyncio.Event] = {}
        self._extension = Extension(link)

    def __contains__(self, target: object) -> bool:
        return target in self._sessions

    async def arrive(self) -> None:
        await self._extension.load()

    async def open(self) -> str | None:
        """An empty tab in rae's group, behind the others. None when Chrome has no group for it."""
        with contextlib.suppress(TimeoutError, DevToolsError):
            return await asyncio.wait_for(self._extension.open(), _PATIENCE)
        return None

    async def opened(self, target: str, *, to_front: bool) -> None:
        """``to_front`` for a tab opened behind the others, so that nobody sees it empty: it comes to the front with its page."""
        self._sessions[target] = ""
        try:
            session = self._sessions[target] = await self._link.attach(target)
            answered, drawn = self._answered[session], self._drawn[session] = asyncio.Event(), asyncio.Event()
            await self._link.call("Page.enable", session=session)
            script = {"source": LABEL.read_text(encoding="utf-8"), "worldName": "rae", "runImmediately": True}
            await self._link.call("Page.addScriptToEvaluateOnNewDocument", script, session)
        except DevToolsError:
            if to_front:
                await self._link.call("Target.activateTarget", {"targetId": target})
            return
        if to_front:
            history = await self._link.call("Page.getNavigationHistory", session=session)
            if _is_empty(history["entries"][history["currentIndex"]]["url"]):
                await answered.wait()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(drawn.wait(), _PATIENCE)
            await self._link.call("Page.bringToFront", session=session)

    def event(self, method: str, params: dict[str, Any], session: str) -> None:
        if method == "Page.frameNavigated" and not params["frame"].get("parentId") and session in self._answered:
            if not _is_empty(params["frame"].get("url", "")):
                self._answered[session].set()
        elif method == "Page.domContentEventFired" and session in self._drawn and self._answered[session].is_set():
            self._drawn[session].set()
        elif method == "Target.detachedFromTarget":
            self._sessions = {target: held for target, held in self._sessions.items() if held != params.get("sessionId")}

    async def leave(self) -> None:
        """Gives the tabs left open back as they were."""
        for session in list(self._sessions.values()):
            with contextlib.suppress(DevToolsError):
                await self._link.call("Runtime.evaluate", {"expression": _LEAVE}, session, timeout=1.0)
        await self._extension.remove()


def _is_empty(url: str) -> bool:
    return not url or url.startswith("about:blank")


class Extension:
    """Shared by the runs of rae in the same Chrome: the last one to end removes it."""

    def __init__(self, link: Link) -> None:
        self._link = link
        self._worker = ""
        self._sessions: dict[str, str] = {}
        self._groups: set[int] = set()
        self._ready = asyncio.Lock()

    async def load(self) -> None:
        """Older Chromes, some companies' and one on another machine refuse it: the tabs are then not grouped."""
        async with self._ready:
            self._worker = ""
            with contextlib.suppress(DevToolsError):
                wait_for_another = 10 if await self._workers() else 0
                for tried in range(60):
                    if tried == wait_for_another:
                        await self._link.call("Extensions.loadUnpacked", {"path": str(EXTENSION)})
                    if worker := await self._join():
                        self._worker = worker
                        return
                    await asyncio.sleep(0.05)

    async def _workers(self) -> list[dict[str, Any]]:
        found = await self._link.call("Target.getTargets", {"filter": [{"type": "service_worker"}]})
        return [info for info in found["targetInfos"] if info["url"].endswith(f"/{_WORKER}")]

    async def _join(self) -> str:
        """The session of the worker that is at work, or nothing when none has read its script yet."""
        for info in await self._workers():
            session = self._sessions.get(info["targetId"], "")
            if not self._link.holds(session):
                session = self._sessions[info["targetId"]] = await self._link.attach(info["targetId"])
                await self._link.call("Runtime.runIfWaitingForDebugger", session=session)  # the tool has new workers wait
            if await self._run("typeof arrive === 'function' && arrive()", session):
                return session
        return ""

    async def _run(self, script: str, session: str) -> Any:
        asked = {"expression": script, "awaitPromise": True, "returnByValue": True}
        answer = await self._link.call("Runtime.evaluate", asked, session, timeout=2.0)
        if "exceptionDetails" in answer:
            raise DevToolsError(f"the extension failed: {answer['exceptionDetails'].get('text')}")
        return answer.get("result", {}).get("value")

    async def _ask(self, script: str) -> Any:
        try:
            return await self._run(script, self._worker)
        except DevToolsError:
            if self._link.holds(self._worker) and await self._run("alive()", self._worker):
                raise
            await self.load()  # another run of rae has replaced or removed it
            return await self._run(script, self._worker)

    async def open(self) -> str | None:
        """The page of a new tab in the group, told from the others by an address of its own."""
        async with self._ready:
            pass
        if not self._worker:
            return None
        address = f"about:blank#rae-{secrets.token_hex(8)}"
        group = await self._ask(f"openInGroup({json.dumps(address)})")
        if group is not None:
            self._groups.add(group)
        found = await self._link.call("Target.getTargets", {"filter": [{"type": "page"}]})
        return next((info["targetId"] for info in found["targetInfos"] if info["url"] == address), None)

    async def remove(self) -> None:
        if not self._worker:
            return
        with contextlib.suppress(DevToolsError):
            left = await self._ask(f"leave({json.dumps(sorted(self._groups))})")
            workers = await self._workers()
            if workers and left <= 0:
                await self._link.call("Extensions.uninstall", {"id": workers[0]["url"].split("/")[2]}, timeout=2.0)
