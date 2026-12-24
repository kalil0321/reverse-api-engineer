"""Stopping a turn without leaving work running on the server."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
from typing import TYPE_CHECKING, Any

import httpx2 as httpx

from .client import (
    is_transient_http_status,
)
from .events import debug_log
from .redact import redact_urls
from .settings import OpenCodeSetupError

if TYPE_CHECKING:
    from .engineer import OpenCodeEngineer

CLEANUP_RETRY = 0.5  # a cleanup request that failed is sent again once, this long after


async def _cleanup(send: Callable[[], Awaitable[httpx.Response]]) -> str | None:
    """Sends a cleanup request, and again once if it failed in a way that may pass. Why it failed, else None: what is
    already gone counts as done."""
    failure: str | None = None
    for attempt in range(2):
        if attempt:
            await asyncio.sleep(CLEANUP_RETRY)
        try:
            response = await send()
        except httpx.HTTPError as e:
            failure = redact_urls(str(e) or type(e).__name__)
            continue
        if response.status_code < 400 or response.status_code == 404:
            return None
        failure = f"HTTP {response.status_code}"
        if not is_transient_http_status(response.status_code):
            break
    return failure


class TurnStop:
    """Interrupts a turn, its subagents and its jobs."""

    def __init__(self, engineer: OpenCodeEngineer) -> None:
        self.engineer = engineer

    async def stopped(self, event_task: asyncio.Task | None) -> None:
        """A run stopped from rae: its text ends, its event stream stops updating the UI, and OpenCode stops working."""
        self.engineer._stopping = True
        self.engineer.opencode_ui.stop_streaming()
        if event_task is not None:
            event_task.cancel()
        if self.engineer._prompted:
            await self.stop_work()

    async def abandon(self) -> None:
        """A turn that failed on rae's side once the prompt was sent: OpenCode would go on working without it."""
        if self.engineer._prompted:
            await self.stop_work()

    async def stop_work(self) -> None:
        """Stops all the run's work, once per turn, in a task of its own that a second stop cannot cut short. A prompt
        cancelled before delivery started nothing: there is nothing to stop."""
        if self.engineer._withdrawn:
            return
        if self.engineer._cleanup is None:
            self.engineer._cleanup = asyncio.create_task(self.stop_all())
        await asyncio.shield(self.engineer._cleanup)

    async def stop_all(self) -> None:
        """The prompt if it is still queued, the sessions first so that no more work starts, the background jobs an
        interrupted session leaves running, then a second look for jobs started meanwhile."""
        try:
            async with self.engineer._client(5.0) as client:
                await self.cancel_prompt(client)
                interrupted: set[str] = set()
                await self.interrupt(client, set(self.engineer.sessions.ours()), interrupted)
                tried: set[str] = set()
                for last in (False, True):
                    running = await self.jobs_to_cancel(client, warn=last)
                    new = [job for job in running if job.get("id") and str(job["id"]) not in tried]
                    tried |= {str(job["id"]) for job in new}
                    await asyncio.gather(*(self.cancel_job(client, str(job["id"])) for job in new))
                    await self.interrupt(client, {str(job["sessionID"]) for job in new if job.get("sessionID")}, interrupted)
        except Exception as e:
            debug_log(f"Interrupt failed: {e}")

    async def interrupt(self, client: httpx.AsyncClient, sessions: set[str], done: set[str]) -> None:
        async def one(sid: str) -> None:
            failure = await _cleanup(partial(client.post, f"/api/session/{sid}/interrupt"))
            if failure:
                self.engineer.opencode_ui.compatibility_warning(f"rae could not interrupt OpenCode session {sid} ({failure}): it may go on working.")

        todo = sorted(sessions - done)
        done.update(todo)
        await asyncio.gather(*(one(sid) for sid in todo))

    async def cancel_job(self, client: httpx.AsyncClient, job_id: str) -> None:
        failure = await _cleanup(partial(client.post, f"/api/experimental/job/{job_id}/cancel"))
        if failure:
            self.engineer.opencode_ui.compatibility_warning(
                f"rae could not cancel background job {job_id} of the run in OpenCode ({failure}): it may still be running there."
            )

    async def jobs_to_cancel(self, client: httpx.AsyncClient, *, warn: bool) -> list[dict[str, Any]]:
        """The run's running jobs as OpenCode lists them; those its events reported when it cannot list them."""
        failure = ""
        for attempt in range(2):
            if attempt:
                await asyncio.sleep(CLEANUP_RETRY)
            try:
                return await self.engineer.sessions.running_jobs(client)
            except httpx.HTTPStatusError as e:
                failure = f"HTTP {e.response.status_code}"
                if not is_transient_http_status(e.response.status_code):
                    break
            except (httpx.HTTPError, OpenCodeSetupError, ValueError) as e:
                failure = redact_urls(str(e) or type(e).__name__)
        if warn:
            self.engineer.opencode_ui.compatibility_warning(
                f"rae could not list the run's background jobs in OpenCode ({failure}): it cancels the ones it heard of."
            )
        return [{"id": job_id} for job_id, status in self.engineer._jobs.items() if status == "running"]

    async def cancel_prompt(self, client: httpx.AsyncClient) -> None:
        """Takes this turn's prompt out of the session's inbox when the agent has not got it, so that no later turn
        runs it. Only its id names it: without one, nothing is taken out, as another client may have queued the same."""
        sid = self.engineer._session_id
        if not sid or (self.engineer._prompt_id is not None and self.engineer._prompt_id in self.engineer._delivered):
            return
        if self.engineer._prompt_id is None:
            self.engineer.opencode_ui.compatibility_warning(
                "rae stopped before OpenCode said which inbox item its prompt became, so the session may still run it: "
                "check its inbox before resuming it."
            )
            return
        failure = await _cleanup(partial(client.delete, f"/api/session/{sid}/inbox/{self.engineer._prompt_id}"))
        if failure:
            self.engineer.opencode_ui.compatibility_warning(
                f"rae could not take its prompt out of the OpenCode session's inbox ({failure}): the session may still run it."
            )
