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
_OPENING = 8.0


class WorkingTabs:
    def __init__(self, link: Link) -> None:
        self._link = link
        self._sessions: dict[str, str] = {}
        """rae's own session in each tab."""
        self._scripts: dict[str, str] = {}
        self._addresses: set[str] = set()
        """Where rae's tabs are until their site answers."""
        self._answered: dict[str, asyncio.Event] = {}
        self._drawn: dict[str, asyncio.Event] = {}
        self._extension = Extension(link)

    def __contains__(self, target: object) -> bool:
        return target in self._sessions

    async def arrive(self) -> None:
        await self._extension.load()

    async def open(self) -> str | None:
        """An empty tab in rae's group, behind the others. None when Chrome has no group for it."""
        address = f"about:blank#rae-{secrets.token_hex(8)}"
        self._addresses.add(address)
        with contextlib.suppress(TimeoutError, DevToolsError):
            async with asyncio.timeout(_OPENING):
                await self._extension.open(address)
        with contextlib.suppress(DevToolsError):  # the tab may be there even when its extension has not answered
            return await self._extension.page_at(address)
        return None

    async def opened(self, target: str, *, to_front: bool) -> None:
        """``to_front`` for a tab opened behind the others, so that nobody sees it empty: it comes to the front with its page."""
        self._sessions[target] = ""
        try:
            session = self._sessions[target] = await self._link.attach(target)
            answered, drawn = self._answered[session], self._drawn[session] = asyncio.Event(), asyncio.Event()
            await self._link.call("Page.enable", session=session)
            script = {"source": LABEL.read_text(encoding="utf-8"), "worldName": "rae", "runImmediately": True}
            added = await self._link.call("Page.addScriptToEvaluateOnNewDocument", script, session)
            self._scripts[session] = added.get("identifier", "")
        except DevToolsError:
            if to_front:
                await self._link.call("Target.activateTarget", {"targetId": target})
            return
        if to_front:
            history = await self._link.call("Page.getNavigationHistory", session=session)
            if _is_empty(history["entries"][history["currentIndex"]]["url"]):
                await answered.wait()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(_PATIENCE):
                    await drawn.wait()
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
        """Gives the tabs left open back as they were, and closes those still empty."""
        # All at once: a tab whose site does not answer does not answer either, and there is little time.
        labels = (self._remove_label(session) for session in self._sessions.values())
        await asyncio.gather(self._extension.remove(), *labels, return_exceptions=True)
        found = await self._link.call("Target.getTargets", {"filter": [{"type": "page"}]}, timeout=1.0)
        for info in found["targetInfos"]:
            if info["url"] in self._addresses:
                await self._link.call("Target.closeTarget", {"targetId": info["targetId"]}, timeout=1.0)

    async def _remove_label(self, session: str) -> None:
        with contextlib.suppress(DevToolsError):
            script = {"identifier": self._scripts.get(session, "")}
            await self._link.call("Page.removeScriptToEvaluateOnNewDocument", script, session, timeout=1.0)
        with contextlib.suppress(DevToolsError):
            await self._link.call("Runtime.evaluate", {"expression": _LEAVE}, session, timeout=1.0)


def _is_empty(url: str) -> bool:
    return not url or url.startswith("about:blank")


class Extension:
    """Shared by the runs of rae in the same Chrome: the last one to end removes it."""

    def __init__(self, link: Link) -> None:
        self._link = link
        self._id = ""
        """Set from the moment Chrome has it because of this run."""
        self._worker = ""
        self._sessions: dict[str, str] = {}
        self._dead: set[str] = set()
        """Workers that Chrome still lists and that no longer answer."""
        self._tabs: list[int] = []
        self._ready = asyncio.Lock()
        self._leaving = False

    async def load(self) -> None:
        """Older Chromes, some companies' and one on another machine refuse it: the tabs are then not grouped."""
        async with self._ready:
            self._worker, loaded = "", False
            with contextlib.suppress(DevToolsError):
                for tried in range(60):
                    # A worker removed before it has started stays in Chrome for good: once loaded, it is given the time.
                    if self._leaving and (not loaded or tried > 20):
                        return
                    if not loaded and (tried == 10 or not await self._workers()):
                        self._id = (await self._link.call("Extensions.loadUnpacked", {"path": str(EXTENSION)}))["id"]
                        loaded = True
                    if worker := await self._join(patience=2.0 if loaded else 0.5):
                        self._worker = worker
                        return
                    await asyncio.sleep(0.05)

    async def _workers(self) -> list[dict[str, Any]]:
        found = await self._link.call("Target.getTargets", {"filter": [{"type": "service_worker"}]})
        return [info for info in found["targetInfos"] if info["url"].endswith(f"/{_WORKER}") and info["targetId"] not in self._dead]

    async def _join(self, patience: float) -> str:
        """The session of the worker that is at work, or nothing when none has read its script yet."""
        for info in await self._workers():
            session = self._sessions.get(info["targetId"], "")
            try:
                if not self._link.holds(session):
                    session = self._sessions[info["targetId"]] = await self._link.attach(info["targetId"])
                    # The tool has new workers wait.
                    await self._link.call("Runtime.runIfWaitingForDebugger", session=session, timeout=patience)
                if await self._run("typeof arrive === 'function' && arrive()", session, patience):
                    return session
            except DevToolsError:
                self._dead.add(info["targetId"])
        return ""

    async def _run(self, script: str, session: str, timeout: float = 2.0) -> Any:
        asked = {"expression": script, "awaitPromise": True, "returnByValue": True}
        answer = await self._link.call("Runtime.evaluate", asked, session, timeout)
        if "exceptionDetails" in answer:
            raise DevToolsError(f"the extension failed: {answer['exceptionDetails'].get('text')}")
        return answer.get("result", {}).get("value")

    async def open(self, address: str) -> None:
        """A tab in the group, at an address no other has."""
        async with self._ready:
            pass
        if not self._worker:
            return
        script = f"openInGroup({json.dumps(address)})"
        try:
            self._tabs.append(await self._run(script, self._worker, timeout=_OPENING))
        except DevToolsError:
            if self._link.holds(self._worker) and await self._run("alive()", self._worker):
                raise
            await self.load()  # another run of rae has replaced or removed it
            if self._worker and await self.page_at(address) is None:
                self._tabs.append(await self._run(script, self._worker, timeout=_OPENING))

    async def page_at(self, address: str) -> str | None:
        found = await self._link.call("Target.getTargets", {"filter": [{"type": "page"}]})
        return next((info["targetId"] for info in found["targetInfos"] if info["url"] == address), None)

    async def remove(self) -> None:
        self._leaving = True
        async with self._ready:  # Chrome may be adding it right now
            pass
        left = 0
        with contextlib.suppress(DevToolsError):
            if self._worker:
                left = await self._run(f"leave({json.dumps(self._tabs)})", self._worker)
                self._id = self._id or next((info["url"].split("/")[2] for info in await self._workers()), "")
        if self._id and left <= 0:
            with contextlib.suppress(DevToolsError):
                await self._link.call("Extensions.uninstall", {"id": self._id}, timeout=2.0)
