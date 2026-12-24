"""A turn's event stream: read, reconnected, and declared over."""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any

import httpx2 as httpx

from .client import (
    HTTP_RETRY_ATTEMPTS,
    is_transient_http_status,
    retry_backoff_delay,
    retry_stats,
)
from .events import _dict, _refused, debug_log, format_duration, format_error, read_lines
from .redact import redact_urls

if TYPE_CHECKING:
    from .engineer import OpenCodeEngineer

# How long the run's sessions must stay quiet before the turn counts as over: a parent that has finished
# starts again when one of its background subagents reports back.
SETTLE = 1.5


class TurnStream:
    """Reads the server's events during a turn and decides when the turn is over."""

    def __init__(self, engineer: OpenCodeEngineer) -> None:
        self.engineer = engineer
        self._arriving: set[str] = set()  # subagents the stream announced, before the turn has taken the news
        self._connected: asyncio.Event | None = None

    async def read(self, client: httpx.AsyncClient, connected: asyncio.Event) -> None:
        """Follows OpenCode's events until the turn ends; the reason it failed, if it did, is in ``_last_error``.

        A failure here leaves the prompt running on the server, so the run's sessions are interrupted.
        """
        self.engineer.opencode_ui.start_streaming()
        self.engineer._last_activity = time.monotonic()
        self._connected = connected
        try:
            started = time.monotonic()
            attempt = 1
            while True:
                self.engineer._attempts = max(self.engineer._attempts, attempt)
                async with client.stream("GET", "/api/event", params=self.engineer._location, timeout=None) as response:
                    if not connected.is_set() and attempt < HTTP_RETRY_ATTEMPTS and is_transient_http_status(response.status_code):
                        retry_delay = retry_backoff_delay(attempt - 1, response)
                    else:
                        extensions = getattr(response, "extensions", None)
                        if isinstance(extensions, dict):
                            extensions["rae_attempts"] = attempt
                            extensions["rae_elapsed"] = time.monotonic() - started
                        response.raise_for_status()
                        # A reader task feeds a queue: waiting on the stream itself with a timeout would cancel, and so
                        # close, the stream at the first quiet moment.
                        lines: asyncio.Queue[str | BaseException | None] = asyncio.Queue()
                        self.engineer._lines = lines
                        reader = asyncio.create_task(read_lines(response, lines, self.arrived))
                        try:
                            while True:
                                # A check falls due even under a steady flow of other sessions' events.
                                if self.next_check() <= 0:
                                    if await self.turn_over(client):
                                        if self.engineer._last_error:
                                            break
                                        return
                                    continue
                                try:
                                    line = await asyncio.wait_for(lines.get(), timeout=max(self.next_check(), 0.001))
                                except TimeoutError:
                                    continue
                                if isinstance(line, BaseException):
                                    raise line
                                if line is None:
                                    if self.engineer._settle_at is not None and await self.quiet_twice(client):
                                        return  # the turn was over: OpenCode says nothing of the run still works
                                    self.engineer._last_error = self.engineer._last_error or "OpenCode closed its event stream before the turn ended."
                                    break
                                if await self.take(client, line):
                                    if self.engineer._last_error:
                                        break
                                    return
                        finally:
                            reader.cancel()
                            await asyncio.wait({reader}, timeout=1.0)
                        break
                self.engineer._stream_retry_until = time.monotonic() + retry_delay
                try:
                    await asyncio.sleep(retry_delay)
                finally:
                    self.engineer._stream_retry_until = 0.0
                attempt += 1
        except httpx.HTTPStatusError as e:
            attempts, elapsed = retry_stats(e.response)
            suffix = f" after {attempts} attempts ({elapsed:.1f}s)" if attempts > 1 else ""
            self.engineer._last_error = self.engineer._untested(f"OpenCode refused its event stream (HTTP {e.response.status_code}){suffix}")
        except httpx.HTTPError as e:
            self.engineer._last_error = format_error(e)
            debug_log(f"Event stream failed: {self.engineer._last_error}")
        # A budget can run out before OpenCode has answered the prompt it is already working on.
        if self.engineer._prompted or self.engineer.budget_exceeded:
            await self.engineer.stopping.stop_work()

    def arrived(self, item: str | BaseException | None) -> None:
        """Notes, as the stream delivers them, the lines that can end the turn: its failure, the session's executions,
        and refusals retried in a session of the run's, a subagent announced on the way included."""
        if isinstance(item, BaseException) or (isinstance(item, str) and '"session.execution.' in item and f'"{self.engineer._session_id}"' in item):
            self.engineer._pending_ends.append(item)
        elif isinstance(item, str) and ('"session.created"' in item or '"session.retry.scheduled"' in item):
            try:
                event = json.loads(item[5:].strip())
            except json.JSONDecodeError:
                return
            if not isinstance(event, dict):
                return
            data = _dict(event.get("data"))
            sid, parent = str(data.get("sessionID") or ""), data.get("parentID")
            if event.get("type") == "session.created" and parent and (self.engineer.sessions.is_ours(parent) or parent in self._arriving):
                self._arriving.add(sid)
            elif event.get("type") == "session.retry.scheduled" and (self.engineer.sessions.is_ours(sid) or sid in self._arriving):
                if _refused(_dict(data.get("error"))):
                    self.engineer._pending_ends.append(item)

    async def take(self, client: httpx.AsyncClient, line: str) -> bool:
        """One line of the event stream; True once the turn has to end now."""
        if self.engineer._pending_ends and self.engineer._pending_ends[0] is line:
            self.engineer._pending_ends.popleft()
        # Comments such as ": heartbeat" keep the connection open and say nothing about the run.
        if not line.startswith("data:"):
            return False
        try:
            event = json.loads(line[5:].strip())
        except json.JSONDecodeError as e:
            debug_log(f"Unreadable event: {e}")
            return False
        if not isinstance(event, dict):
            return False
        kind = event.get("type")
        if kind == "server.connected":
            if self._connected is not None:
                self._connected.set()
            return False
        data = event.get("data")
        return isinstance(kind, str) and isinstance(data, dict) and await self.engineer.sessions.on_event(client, kind, data)

    async def drain(self, client: httpx.AsyncClient) -> bool:
        """Takes the events that were in when it started, which the checks just made may not have accounted for; True
        once the turn has to end now. Events coming in meanwhile wait: a busy stream cannot keep the turn open."""
        lines = self.engineer._lines
        if lines is None:
            return False
        for _ in range(lines.qsize()):
            line = lines.get_nowait()
            if isinstance(line, BaseException):
                raise line
            if line is None:
                lines.put_nowait(None)  # the stream's end, always its last item: the loop's to see
                return False
            if await self.take(client, line):
                return True
        return False

    def next_check(self) -> float:
        """Seconds until the stream's silence, or a quiet turn, has to be looked at; 0 or less once due."""
        due = self.engineer._last_activity + self.engineer.silence_limit
        if self.engineer._settle_at is not None:
            due = min(due, self.engineer._settle_at)
        return due - time.monotonic()

    async def turn_over(self, client: httpx.AsyncClient) -> bool:
        """Called when a check is due: True once the turn has ended, well or not.

        A turn is over when OpenCode twice says that nothing of the run works any more, with no event of the run in
        between: an agent whose subagent or background command reports back starts again a moment after it stopped.
        """
        now = time.monotonic()
        if self.failed():
            return True
        if self.engineer._settle_at is not None and now >= self.engineer._settle_at:
            working = await self.engineer.sessions.still_working(client)
            if self.engineer._last_error:
                return True
            if working:
                self.engineer._idle_since = None
            elif self.engineer._idle_since is not None:
                # What came in while OpenCode was asked: the run may have gone on, or failed, since it answered.
                if await self.drain(client):
                    return True
                # An execution's end, or the stream's failure, still in the queue goes first.
                if self.engineer._idle_since is not None and not self.engineer._pending_ends:
                    self.engineer.opencode_ui.session_status("idle")
                    return True
            else:
                self.engineer._idle_since = now
            self.settle(keep=True)
        if self.engineer._form_tasks:
            self.engineer._last_activity = now  # the user is answering the agent's question
        elif now - self.engineer._last_activity >= self.engineer.silence_limit:
            silent = now - self.engineer._last_activity
            attempts = max(self.engineer._attempts, 1)
            self.engineer._last_error = (
                f"OpenCode sent nothing for {format_duration(silent)} after {attempts} "
                f"{'attempt' if attempts == 1 else 'attempts'}; the turn was stopped."
            )
            return True
        return False

    def settle(self, keep: bool = False) -> None:
        """Starts or stops the wait that ends a turn whose sessions have all gone quiet; ``keep`` starts it again
        after a check that found the run still working."""
        quiet = (
            self.own_outcome() == "succeeded"
            and not self.engineer._running
            and not self.engineer._inbox
            and not any(status == "running" for status in self.engineer._jobs.values())
        )
        if not quiet:
            self.engineer._settle_at = None
        elif keep or self.engineer._settle_at is None or self.engineer._settle_at > time.monotonic():
            self.engineer._settle_at = time.monotonic() + SETTLE

    async def quiet_twice(self, client: httpx.AsyncClient) -> bool:
        """With no stream left to watch: whether OpenCode says nothing of the run works, twice, a settle apart. True
        too when it cannot say, with ``_last_error`` saying why."""
        working = await self.engineer.sessions.still_working(client)
        if self.engineer._last_error or working:
            return bool(self.engineer._last_error)
        await asyncio.sleep(SETTLE)
        working = await self.engineer.sessions.still_working(client)
        return bool(self.engineer._last_error) or not working

    def own_end(self) -> tuple[str, dict[str, Any]] | None:
        """How the session's execution of this turn's prompt went, once it is over: the last execution event after
        the prompt's delivery, if that one is an end. Events can come in before rae knows the prompt's id."""
        if self.engineer._prompt_id is None or self.engineer._prompt_id not in self.engineer._delivered:
            return None
        after = self.engineer._delivered[self.engineer._prompt_id]
        last = next((event for event in reversed(self.engineer._own_log) if event[0] > after), None)
        if last is None or last[1] == "session.execution.started":
            return None
        return last[1].removeprefix("session.execution."), last[2]

    def own_outcome(self) -> str | None:
        end = self.own_end()
        return end[0] if end else None

    def failed(self) -> bool:
        """Records why this turn failed, if it did; True then. Every execution since the prompt's delivery counts:
        rae may learn the prompt's id only after a failed execution and a later one."""
        if self.engineer._prompt_id in self.engineer._cancelled and self.engineer._prompt_id not in self.engineer._delivered and not self.engineer._stopping:
            self.engineer._withdrawn = True
            self.engineer._last_error = "OpenCode cancelled the prompt before the agent got it: another client of that server may have done it."
            return True
        after = self.engineer._delivered.get(self.engineer._prompt_id) if self.engineer._prompt_id is not None else None
        if after is None:
            return False
        for seq, kind, data in self.engineer._own_log:
            outcome = kind.removeprefix("session.execution.")
            if seq <= after:
                continue
            if outcome == "failed":
                error = _dict(data.get("error"))
                message = str(error.get("message") or "OpenCode could not finish the turn.")
                if _refused(error):
                    self.engineer._last_error = redact_urls(f"The provider refused the request: {message}")
                else:
                    status = error.get("status")
                    self.engineer._last_error = redact_urls(f"{error.get('type') or 'error'}{f' ({status})' if status else ''}: {message}")
                return True
            if outcome == "interrupted" and not self.engineer._stopping:
                self.engineer._last_error = f"OpenCode stopped the turn ({redact_urls(str(data.get('reason') or 'no reason given'))})."
                return True
        return False
