"""Which sessions, jobs and costs belong to a run, from OpenCode's events."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

import httpx2 as httpx

from ..pricing import calculate_cost, get_model_pricing
from .catalog import opencode_model_is_free
from .client import is_transient_http_status, opencode_data, opencode_request
from .events import _dict, _questions, _refused, content_text, debug_log, form_value, usage_of
from .redact import redact_urls
from .settings import OpenCodeSetupError

if TYPE_CHECKING:
    from .engineer import OpenCodeEngineer

# How long the run's state may stay unreadable, for reasons that may pass, before the turn fails.
STATE_RETRY_LIMIT = 60.0


# Events that name the session they belong to under ``sessionID``.
_SESSION_EVENTS = (
    "session.execution.",
    "session.tool.",
    "session.text.",
    "session.reasoning.",
    "session.step.",
    "session.usage.updated",
    "session.retry.scheduled",
    "session.inbox.",
    "session.compaction.ended",
    "permission.asked",
)


class SessionTracker:
    """Follows the run's session and the subagents and jobs it opens."""

    def __init__(self, engineer: OpenCodeEngineer) -> None:
        self.engineer = engineer
        self.model_info: dict[str, Any] = {}
        self._lineage: dict[str, bool] = {}  # other sessions seen: whether each descends from ours
        self._texts: dict[str, str] = {}  # "<message id>:<ordinal>" -> the text so far
        self._session_totals: dict[str, dict[str, float]] = {}  # each session's usage so far, OpenCode's own count
        self._seq = 0
        self._unknown_now = False  # the state check under way could not say everything
        self._state_unknown_since: float | None = None  # when OpenCode first could not say what of the run works

    async def running_jobs(self, client: httpx.AsyncClient) -> list[dict[str, Any]]:
        """The background work of the run's session tree: subagents, commands and the rest."""
        params = {"sessionID": str(self.engineer._session_id), "descendants": "true", "status": "running"}
        jobs = opencode_data(await client.get("/api/experimental/job", params=params))
        return [job for job in jobs if isinstance(job, dict)] if isinstance(jobs, list) else []

    async def still_working(self, client: httpx.AsyncClient) -> bool:
        """Whether anything of the run still works: the prompt not taken yet, a session of the run active, or a job
        running under it. A server that cannot say counts as still working: the silence limit ends the turn if it
        never answers."""
        if not self.engineer._prompt_delivered():
            return True
        self._unknown_now = False
        try:
            active = opencode_data(await client.get("/api/session/active"))
            if await self.running_jobs(client):
                return self.known(True)
            # A finished job's result waits in the agent's inbox, and starts it again once delivered.
            if opencode_data(await client.get(f"/api/session/{self.engineer._session_id}/inbox")):
                return self.known(True)
        except httpx.HTTPStatusError as e:
            status, request = e.response.status_code, e.request
            if not is_transient_http_status(status):
                self.engineer._last_error = self.engineer._untested(
                    f"OpenCode answered HTTP {status} to {request.method} {request.url.path}, which rae reads to know when a turn is over"
                ) + "."
                return False
            return self.state_unknown(f"HTTP {status} from {request.method} {request.url.path}")
        except (httpx.HTTPError, OpenCodeSetupError, ValueError) as e:
            return self.state_unknown(str(e) or type(e).__name__)
        if not isinstance(active, dict):
            return self.state_unknown("OpenCode answered GET /api/session/active without a list of active sessions")
        listed = list(active)
        # A session known to be the run's settles it, whatever other session cannot be looked up.
        if any(self.is_ours(sid) for sid in listed):
            return self.known(True)
        for sid in listed:
            if await self.belongs(client, sid, unknown=True):
                return self.known(True)
        return self.known(False)

    def known(self, working: bool) -> bool:
        """The check's answer; one that could say everything ends the time the run's state has been unknown."""
        if not self._unknown_now:
            self._state_unknown_since = None
        return working

    def state_unknown(self, reason: str) -> bool:
        """A server that cannot say what runs, for a reason that may pass, counts as still working for a while."""
        self._unknown_now = True
        now = time.monotonic()
        if self._state_unknown_since is None:
            self._state_unknown_since = now
        if now - self._state_unknown_since >= STATE_RETRY_LIMIT:
            self.engineer._last_error = f"OpenCode could not say for {STATE_RETRY_LIMIT:.0f}s whether the run still works ({redact_urls(reason)})."
            return False
        debug_log(f"Run state unknown: {reason}")
        return True

    async def known_subagents(self, client: httpx.AsyncClient, sid: str) -> None:
        """A reopened session's subagents from earlier turns, with the usage they had: they may work again."""
        pending, seen = [sid], {sid}
        while pending and len(seen) < 200:
            parent = pending.pop()
            children: list[Any] = []
            cursor: str | None = None
            try:
                while True:
                    params = {"parentID": parent, **({"cursor": cursor} if cursor else {})}
                    page = await client.get("/api/session", params=params)
                    found = opencode_data(page)
                    children.extend(found if isinstance(found, list) else [])
                    cursor = _dict(_dict(page.json()).get("cursor")).get("next")
                    if not cursor or not found:
                        break
            except (httpx.HTTPError, OpenCodeSetupError, ValueError) as e:
                debug_log(f"Subagents of {parent} unknown: {e}")
            for child in children:
                child_id = str(_dict(child).get("id") or "")
                if child_id and child_id not in seen:
                    seen.add(child_id)
                    pending.append(child_id)
                    self.engineer._child_sessions.add(child_id)
                    self._lineage[child_id] = True
                    self.engineer._baselines[child_id] = usage_of(_dict(child))

    def ours(self) -> set[str]:
        return {str(self.engineer._session_id), *self.engineer._child_sessions} if self.engineer._session_id else set(self.engineer._child_sessions)

    async def belongs(self, client: httpx.AsyncClient, sid: object, unknown: bool = False) -> bool:
        """Whether a session is the run's or descends from it. A subagent reopened in this turn has no new
        ``session.created``, so an unknown session is looked up once, through its parents."""
        if not isinstance(sid, str) or not sid:
            return False
        if self.is_ours(sid):
            return True
        if sid in self._lineage:
            return self._lineage[sid]
        chain, current, ours = [], sid, False
        for _ in range(8):
            try:
                info = _dict(opencode_data(await client.get(f"/api/session/{current}")))
            except httpx.HTTPStatusError as e:
                if is_transient_http_status(e.response.status_code):
                    # Not remembered: asked again on the session's next event, or at the next check.
                    return self.state_unknown(f"HTTP {e.response.status_code} from GET /api/session/{current}") if unknown else False
                self._lineage[current] = False  # a session rae may not see is no session of the run
                break
            except (httpx.HTTPError, OpenCodeSetupError, ValueError) as e:
                return self.state_unknown(str(e) or type(e).__name__) if unknown else False
            chain.append((current, info))
            parent = info.get("parentID")
            if not parent or parent in self._lineage:
                ours = bool(parent) and (self.is_ours(parent) or self._lineage.get(str(parent), False))
                break
            if self.is_ours(parent):
                ours = True
                break
            current = str(parent)
        for found, info in chain:
            self._lineage[found] = ours
            if ours:
                self.engineer._child_sessions.add(found)
                self.engineer._baselines.setdefault(found, usage_of(info))
        return ours

    async def on_event(self, client: httpx.AsyncClient, kind: str, data: dict[str, Any]) -> bool:  # noqa: C901 — one branch per event
        """Shows one event of the run's sessions; True once the turn has to end now."""
        if kind == "session.created":
            parent, sid = data.get("parentID"), data.get("sessionID")
            if parent and sid and await self.belongs(client, parent):
                self.engineer._child_sessions.add(str(sid))
                self._lineage[str(sid)] = True
            return False
        if kind == "form.created":
            form = _dict(data.get("form"))
            if await self.belongs(client, form.get("sessionID")):
                self.engineer._last_activity = time.monotonic()
                task = asyncio.create_task(self.answer_form(client, form))
                self.engineer._form_tasks.add(task)
                task.add_done_callback(self.engineer._form_tasks.discard)
            return False
        if kind == "experimental.job.updated":
            info = _dict(data.get("info"))
            # Any background job, a subagent or a command, reports back to its session, which then starts again.
            if await self.belongs(client, info.get("sessionID")):
                self.engineer._jobs[str(info.get("id"))] = str(info.get("status"))
                self.engineer._last_activity = time.monotonic()
                self.engineer._idle_since = None
                self.engineer.stream.settle()
            return False
        if not kind.startswith(_SESSION_EVENTS) or not await self.belongs(client, data.get("sessionID")):
            return False

        sid = str(data["sessionID"])
        own = sid == self.engineer._session_id
        self.engineer._last_activity = time.monotonic()
        self.engineer._idle_since = None
        self._state_unknown_since = None  # the server reports the run's work: a failure to say it before is over
        # A subagent's tool calls and usage belong to the run; its text is the subagent talking to the agent.
        if kind == "session.text.delta" and own:
            key = f"{data.get('assistantMessageID')}:{data.get('ordinal')}"
            delta = str(data.get("delta") or "")
            self._texts[key] = self._texts.get(key, "") + delta
            self.engineer.opencode_ui.update_text(self._texts[key], delta, part_id=key)
        elif kind == "session.text.ended" and own:
            key = f"{data.get('assistantMessageID')}:{data.get('ordinal')}"
            text = str(data.get("text") or self._texts.get(key, ""))
            self._texts[key] = text
            self.engineer.opencode_ui.update_text(text, None, part_id=key)
            if len(text) > 50:
                self.engineer.message_store.save_thinking(text)
        elif kind == "session.tool.input.started":
            self.engineer._tool_names[str(data.get("id"))] = str(data.get("name") or "tool")
        elif kind == "session.tool.called":
            name = self.engineer._tool_names.get(str(data.get("id")), "tool")
            tool_input = _dict(data.get("input"))
            shown = self.engineer._redacted(tool_input)
            if self.engineer._sandbox:
                self.engineer._tool_inputs[str(data.get("id"))] = tool_input
            self.engineer.opencode_ui.tool_start(name, shown, call_id=str(data.get("id")))
            self.engineer.message_store.save_tool_start(name, shown)
        elif kind == "session.tool.success":
            if self.engineer._sandbox:
                self.engineer._sandbox.saved({"content": data.get("content"), "metadata": data.get("metadata")})
            name = self.engineer._tool_names.get(str(data.get("id")), "tool")
            output = self.engineer._redacted(content_text(data.get("content")))
            self.engineer.opencode_ui.tool_result(name, False, output, call_id=str(data.get("id")))
            self.engineer.message_store.save_tool_result(name, False, output)
        elif kind == "session.tool.failed":
            name = self.engineer._tool_names.get(str(data.get("id")), "tool")
            error = _dict(data.get("error"))
            output = redact_urls(str(error.get("message") or content_text(data.get("content")) or "Tool error"))
            output = self.engineer._redacted(output)
            self.engineer.opencode_ui.tool_result(name, True, output, call_id=str(data.get("id")))
            self.engineer.message_store.save_tool_result(name, True, output)
        elif kind == "session.usage.updated":
            self._session_totals[sid] = usage_of(data)
            self.update_usage()
            if self.engineer._over_budget():
                self.engineer._last_error = self.engineer._budget_error()
                return True
        elif kind == "session.retry.scheduled":
            error = _dict(data.get("error"))
            message = str(error.get("message") or "")  # what decides; only redacted copies are shown and kept
            attempt = int(data.get("attempt") or 1)
            self.engineer._attempts = max(self.engineer._attempts, attempt)
            self.engineer.opencode_ui.session_retry(attempt, redact_urls(message))
            # A subagent refused for lack of credit leaves the run waiting on it just the same.
            if _refused(error):
                self.engineer._last_error = redact_urls(f"The provider refused the request: {message}")
                return True
        elif kind == "permission.asked" and data.get("id"):
            # What the user's config would ask about is granted for this once only.
            action = str(data.get("action") or "permission")
            resources = data.get("resources")
            resources = resources if isinstance(resources, list) else []
            self.engineer.opencode_ui.permission_requested(action, ", ".join(map(str, resources)) or action)
            decision, held = {"decision": "once"}, self.engineer._sandbox
            if held:
                call = str(_dict(data.get("source")).get("id"))
                if refused := await held.refusal(action, [str(resource) for resource in resources], self.engineer._tool_inputs.get(call)):
                    decision = {"decision": "reject", "message": refused}
            response = await opencode_request(client, "POST", f"/api/session/{sid}/permission/{data['id']}/reply", json=decision)
            if held and response.status_code == 404:
                return False  # a refusal also ends what the agent asked for at the same time
            if not 200 <= response.status_code < 300:
                self.engineer._last_error = f"Permission approval failed for {action}: OpenCode returned HTTP {response.status_code}."
                return True
            if decision["decision"] == "once":
                self.engineer.opencode_ui.permission_approved(action)
        elif kind == "session.compaction.ended" and own:
            self.engineer.opencode_ui.session_compacted()
        elif kind == "session.inbox.enqueued":
            self.engineer._inbox.add(str(data.get("inboxID")))
        elif kind in ("session.inbox.delivered", "session.inbox.cancelled"):
            self.engineer._inbox.discard(str(data.get("inboxID")))
            if kind == "session.inbox.delivered" and own:
                self._seq += 1
                self.engineer._delivered[str(data.get("inboxID"))] = self._seq
            elif own:
                self.engineer._cancelled.add(str(data.get("inboxID")))
                if self.engineer.stream.failed():
                    return True
        elif kind.startswith("session.execution."):
            if kind == "session.execution.started":
                self.engineer._running.add(sid)
            else:
                self.engineer._running.discard(sid)
            if own:
                self._seq += 1
                self.engineer._own_log.append((self._seq, kind, data))
                if self.engineer.stream.failed():
                    return True
        self.engineer.stream.settle()
        return False

    def update_usage(self) -> None:
        """The turn's usage: what the run's sessions report, less what each had before this turn. Left unknown, not zero,
        while none has reported any."""
        if not self._session_totals:
            return
        totals = dict.fromkeys(("input", "output", "reasoning", "cache_read", "cache_write"), 0.0)
        model = self.engineer._model_ref()
        provider, model_id = model["providerID"], model["id"]
        free = provider == "ollama" or opencode_model_is_free(provider, model_id, self.model_info)
        cost: float | None = 0.0
        for sid, usage in self._session_totals.items():
            before = self.engineer._baselines.get(sid, {})
            tokens = {key: max(usage.get(key, 0.0) - before.get(key, 0.0), 0.0) for key in totals}
            for key, count in tokens.items():
                totals[key] += count
            if cost is None:
                continue
            # OpenCode also reports zero for models it cannot price.
            paid = usage.get("cost", 0.0) - before.get("cost", 0.0)
            if paid > 0 and (not before or "cost" in before):
                cost += paid
            elif free or (before and usage == before):
                continue
            elif get_model_pricing(model_id) is None or ("cost" not in usage and not any(tokens.values())):
                cost = None
            else:
                cost += calculate_cost(
                    model_id=model_id,
                    input_tokens=int(tokens["input"]),
                    output_tokens=int(tokens["output"]),
                    cache_creation_tokens=int(tokens["cache_write"]),
                    cache_read_tokens=int(tokens["cache_read"]),
                    reasoning_tokens=int(tokens["reasoning"]),
                )
        self.engineer.usage_metadata.update(
            {
                "input_tokens": int(totals["input"]),
                "output_tokens": int(totals["output"]),
                "reasoning_tokens": int(totals["reasoning"]),
                "cache_read_tokens": int(totals["cache_read"]),
                "cache_creation_tokens": int(totals["cache_write"]),
                "cost": cost,
                # The key the other engines use: --json usage, /history and /resume read it.
                "estimated_cost_usd": cost,
            }
        )

    async def final_usage(self, client: httpx.AsyncClient) -> None:
        """The sessions' own totals once the turn is over: usage can be reported after an execution ends."""
        for sid in sorted(self.ours()):
            try:
                self._session_totals[sid] = usage_of(_dict(opencode_data(await opencode_request(client, "GET", f"/api/session/{sid}"))))
            except (httpx.HTTPError, OpenCodeSetupError, ValueError) as e:
                debug_log(f"Usage of {sid} unknown: {e}")
                self._session_totals.setdefault(sid, {})
        self.update_usage()

    async def answer_form(self, client: httpx.AsyncClient, form: dict[str, Any]) -> None:
        """Puts an agent's question to the user, the way the other engines do, and sends back the answers.

        A form rae cannot fill is cancelled, so the agent goes on rather than waiting for an answer that never comes.
        """
        sid, form_id = form.get("sessionID"), form.get("id")
        route = f"/api/session/{sid}/form/{form_id}"
        fields = [f for f in form.get("fields") or [] if isinstance(f, dict) and not f.get("hidden")]
        askable = [f for f in fields if f.get("type") in ("string", "multiselect") and f.get("key")]
        try:
            if not askable or len(askable) != len(fields):
                await client.delete(route)
                return
            questions = _questions(form, askable)
            async with self.engineer._asking:
                answers = await self.engineer._ask_user_questions(questions)
            answer = {field["key"]: form_value(field, answers.get(q["question"], "")) for field, q in zip(askable, questions, strict=True)}
            response = await opencode_request(client, "POST", f"{route}/reply", json={"answer": answer})
            if response.status_code >= 400:
                await client.delete(route)
        except httpx.HTTPError as e:
            debug_log(f"Form {form_id} could not be answered: {e}")
            try:
                await client.delete(route)
            except httpx.HTTPError:
                pass

    def is_ours(self, session_id: object) -> bool:
        """The run's session or one of its subagents'."""
        return session_id == self.engineer._session_id or session_id in self.engineer._child_sessions
