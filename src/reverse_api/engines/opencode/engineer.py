"""OpenCode as an engine: rae drives an OpenCode 2 server over its HTTP API.

One call runs one turn: rae opens (or reopens) a session, registers the run's browser server, sends the prompt and
follows the server's event stream until the session's execution ends.
"""

import asyncio
import contextlib
import json
import os
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx2 as httpx
from rich.markup import escape

from ...config import DEFAULT_OPENCODE_MODEL, DEFAULT_OPENCODE_PROVIDER
from ...ui.opencode import OpenCodeUI
from ..base import NON_INTERACTIVE_ASK_USER_MESSAGE, BaseEngineer
from ..ollama.runtime import (
    MIN_OPENCODE_CONTEXT,
    OllamaProviderSetup,
    OllamaSetupError,
    opencode_ollama_env,
    prepare_ollama_model,
    validate_opencode_ollama_provider,
)
from .catalog import opencode_model_reference, validate_opencode_model
from .client import (
    HTTP_RETRY_ATTEMPTS,
    is_transient_http_status,
    opencode_client,
    opencode_data,
    opencode_location,
    opencode_request,
    retry_backoff_delay,
    retry_stats,
)
from .redact import redact_urls
from .server import ensure_opencode_server
from .settings import TESTED_OPENCODE_VERSION, OpenCodeSetupError, opencode_base_url, opencode_silence_limit
from .urls import display_url, is_local_url, url_spans

# Enable debug mode with OPENCODE_DEBUG=1
DEBUG = os.environ.get("OPENCODE_DEBUG", "0") == "1"

# Retry messages that waiting cannot fix: OpenCode would retry them for as long as the turn runs.
OUT_OF_CREDIT = re.compile(r"credit|billing|insufficient|usage exceeded|usage limit|exceeded your current quota|payment required", re.IGNORECASE)
# Query parameters that name an error. Other query values are the request's own and say nothing of a refusal.
_ERROR_CODE_PARAMS = frozenset({"code", "error", "error_code", "errorcode", "error_type", "reason", "type"})

# A turn has no time limit, only a limit on silence: OpenCode sends events while the agent works.
SILENCE_LIMIT = 600.0
CONNECT_WAIT = 10.0
# How long the run's sessions must stay quiet before the turn counts as over: a parent that has finished
# starts again when one of its background subagents reports back.
SETTLE = 1.5
# How long rae waits for the configured model on a server already running; one it just started gets three times as
# long, as its providers list their models over the first seconds.
MODEL_WAIT = 5.0
CLEANUP_RETRY = 0.5  # a cleanup request that failed is sent again once, this long after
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


def _format_duration(seconds: float) -> str:
    if seconds >= 60:
        return f"{seconds:.0f}s ({seconds / 60:.0f} minutes)"
    return f"{seconds:.1f}s"


def debug_log(msg: str) -> None:
    """Print debug message if DEBUG mode is enabled."""
    if DEBUG:
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        print(f"[{ts}] [DEBUG] {redact_urls(msg)}")


def format_error(e: Exception) -> str:
    """Format exception with full details in a pretty, readable format."""
    # What the error says can name the request's URL, which can carry a password or a token: it is redacted before
    # any markup is added around it.
    error_type = escape(type(e).__name__)
    error_msg = escape(redact_urls(str(e)))

    # Build comprehensive error message with pretty formatting
    lines = []

    # Main error line - always show error type and message
    if error_msg:
        lines.append(f"[bold red]✗ {error_type}[/bold red]")
        lines.append(f"  {error_msg}")
    else:
        lines.append(f"[bold red]✗ {error_type}[/bold red] (no message)")

    # Add additional context for specific exception types
    if isinstance(e, httpx.HTTPStatusError):
        if hasattr(e, "response") and e.response is not None:
            try:
                status_code = e.response.status_code
                status_text = escape(redact_urls(e.response.reason_phrase or "Unknown"))
                lines.append(f"\n[dim]HTTP Status:[/dim] [yellow]{status_code}[/yellow] {status_text}")
                attempts, elapsed = retry_stats(e.response)
                if attempts > 1:
                    lines.append(f"[dim]Attempts:[/dim] {attempts} ({elapsed:.1f}s)")

                # Try to parse JSON response for better formatting
                try:
                    response_json = e.response.json()
                    import json

                    response_text = redact_urls(json.dumps(response_json, indent=2)[:1000])  # Limit to 1000 chars
                    lines.append("\n[dim]Response Body:[/dim]")
                    # Split into lines and indent
                    for line in response_text.split("\n"):
                        lines.append(f"  [dim]{escape(line)}[/dim]")
                except Exception:
                    # Fall back to text if not JSON
                    response_text = redact_urls(e.response.text[:500])
                    if response_text:
                        lines.append("\n[dim]Response Body:[/dim]")
                        lines.append(f"  [dim]{escape(response_text)}[/dim]")
            except Exception:
                pass

    elif isinstance(e, httpx.ConnectError):
        lines.append("\n[dim]Unable to connect to OpenCode server[/dim]")
        if error_msg and "Connection refused" not in error_msg:
            lines.append(f"  [dim]{error_msg}[/dim]")

    elif isinstance(e, httpx.ReadError):
        lines.append("\n[dim]Connection was interrupted while reading response[/dim]")
        if error_msg:
            lines.append(f"  [dim]{error_msg}[/dim]")

    elif isinstance(e, httpx.TimeoutException):
        lines.append("\n[dim]Request timed out[/dim]")
        if error_msg:
            lines.append(f"  [dim]{error_msg}[/dim]")

    # In debug mode, include traceback
    if DEBUG:
        import traceback

        tb_str = redact_urls("".join(traceback.format_exception(type(e), e, e.__traceback__)))
        lines.append("\n[dim]Traceback:[/dim]")
        for line in tb_str.split("\n"):
            lines.append(f"  [dim]{escape(line)}[/dim]")

    return "\n".join(lines)


class OpenCodeEngineer(BaseEngineer):
    """Uses OpenCode AI to analyze HAR files and generate Python API scripts."""

    BASE_URL = "http://127.0.0.1:4096"

    # Map short model names to full Anthropic model IDs
    MODEL_MAP = {
        "sonnet": "claude-sonnet-4-6",
        "opus": "claude-opus-4-6",
        "haiku": "claude-haiku-4-5",
    }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # Pop OpenCode-specific kwargs before passing to parent class
        self.opencode_provider, self.opencode_model = opencode_model_reference(
            kwargs.pop("opencode_provider", DEFAULT_OPENCODE_PROVIDER), kwargs.pop("opencode_model", DEFAULT_OPENCODE_MODEL)
        )
        self.BASE_URL = opencode_base_url()
        self.silence_limit = opencode_silence_limit(SILENCE_LIMIT)

        super().__init__(*args, **kwargs)

        from ...repl.ledger import OpenCodeLedgerUI, active

        # OpenCode's own events need their own UI: the session's when it is open, else the plain terminal's.
        bridge = active()
        verbose = kwargs.get("verbose", True)
        self.opencode_ui = OpenCodeLedgerUI(bridge, verbose=verbose) if bridge else OpenCodeUI(verbose=verbose)
        self.ui = self.opencode_ui  # type: ignore[assignment]  # the base class uses our specialized UI too
        self._last_error: str | None = None
        self._session_id: str | None = None
        self._directory: str | None = None  # the session's own, which a reopened session keeps
        self._server_version = ""
        self._child_sessions: set[str] = set()  # subagents run in sessions opened under ours, at any depth
        self._lineage: dict[str, bool] = {}  # other sessions seen: whether each descends from ours
        self._tool_names: dict[str, str] = {}  # call id -> tool, named before the call's input is complete
        self._texts: dict[str, str] = {}  # "<message id>:<ordinal>" -> the text so far
        self._session_totals: dict[str, dict[str, float]] = {}  # each session's usage so far, OpenCode's own count
        self._baselines: dict[str, dict[str, float]] = {}  # usage a session had before this turn
        self._running: set[str] = set()  # the run's sessions in the middle of an execution
        self._jobs: dict[str, str] = {}  # the run's background subagent jobs and their status
        self._inbox: set[str] = set()  # messages queued for the run's sessions, not delivered yet
        self._own_log: list[tuple[int, str, dict[str, Any]]] = []  # the session's executions starting and ending, in order
        self._seq = 0
        self._settle_at: float | None = None
        self._last_activity = 0.0
        self._attempts = 1  # stream connections and provider retries seen this turn
        self._prompted = False  # the prompt reached OpenCode, or may have
        self._prompt_id: str | None = None  # the turn's message in the session's inbox
        self._delivered: dict[str, int] = {}  # inbox messages OpenCode has handed to the agent, and when
        self._cancelled: set[str] = set()  # messages of the session's inbox cancelled before delivery
        self._withdrawn = False  # the prompt was cancelled before the agent got it: it started nothing
        self._cleanup: asyncio.Task | None = None  # stopping the turn's work, once, whatever stops the run
        # Lines that can end the turn, from their arrival until the turn takes them: the check that ends it waits for them.
        self._pending_ends: deque[str | BaseException] = deque()
        self._arriving: set[str] = set()  # subagents the stream announced, before the turn has taken the news
        self._unknown_now = False  # the state check under way could not say everything
        self._state_unknown_since: float | None = None  # when OpenCode first could not say what of the run works
        self._connected: asyncio.Event | None = None
        self._stream_retry_until = 0.0
        self._lines: asyncio.Queue[str | BaseException | None] | None = None
        self._idle_since: float | None = None  # when OpenCode first said the run had stopped working
        self._stopping = False
        self._form_tasks: set[asyncio.Task] = set()
        self._asking = asyncio.Lock()  # the session shows one question at a time

    def _client(self, timeout: float = 30.0) -> httpx.AsyncClient:
        return opencode_client(self.BASE_URL, timeout, warn=self.opencode_ui.compatibility_warning)

    def _report(self, message: str, **kwargs: Any) -> None:
        """Shows and saves why the run failed. The message is redacted already: a second pass could cut its markup."""
        self.opencode_ui.error(message, **kwargs)
        self.message_store.save_error(message)

    @property
    def _location(self) -> dict[str, str]:
        if self._directory:
            return {"location[directory]": self._directory}
        return opencode_location(self.BASE_URL)

    def _model_ref(self) -> dict[str, str]:
        return {"providerID": self.opencode_provider, "id": self.opencode_model}

    def _untested(self, what: str) -> str:
        """Why a route failed, with the version gap that likely explains it."""
        tested = ".".join(str(part) for part in TESTED_OPENCODE_VERSION)
        if self._server_version and self._server_version != tested:
            return f"{what} (OpenCode v{self._server_version}; rae is tested with v{tested})"
        return what

    async def _prepare_server(self, client: httpx.AsyncClient) -> bool:
        """Ensure OpenCode is healthy, starting the managed runtime if needed."""
        try:
            ollama_setup: OllamaProviderSetup | None = None
            env_overrides: dict[str, str] = {}
            # A server on another machine reaches an Ollama rae cannot see: its catalog alone says what it offers.
            if self.opencode_provider == "ollama" and is_local_url(self.BASE_URL):
                ollama_setup = await prepare_ollama_model(self.opencode_model)
                self.opencode_model = ollama_setup.model.name  # the installed model the name was found as
                env_overrides = opencode_ollama_env(ollama_setup)

            server = await ensure_opencode_server(client, base_url=self.BASE_URL, env_overrides=env_overrides)
            self._server_version = str(server.health.get("version") or "")
            if self.resume_session:
                # A reopened session works in its own directory, whose OpenCode config decides its models.
                saved = _dict(opencode_data(await opencode_request(client, "GET", f"/api/session/{self.resume_session}")))
                self._directory = str(_dict(saved.get("location")).get("directory") or "") or None
            if ollama_setup is not None:
                await validate_opencode_ollama_provider(
                    client, self.opencode_model, self._location, base_url=ollama_setup.status.base_url
                )
                self.opencode_ui.ollama_ready(self.opencode_model, ollama_setup.status.started)
            if server.started and server.package:
                self.opencode_ui.server_started(server.package, display_url(self.BASE_URL))
            self.opencode_ui.health_check(server.health)
            if server.version_warning:
                self.opencode_ui.compatibility_warning(server.version_warning)
            # A server lists the models of its slower providers a few seconds after it starts.
            self.opencode_provider, self.opencode_model = await validate_opencode_model(
                client,
                self.opencode_provider,
                self.opencode_model,
                self._location,
                wait=MODEL_WAIT * (3 if server.started else 1),
                aliases=self.MODEL_MAP,
            )
            if self.opencode_provider == "ollama" and ollama_setup is None:
                self.opencode_ui.compatibility_warning(
                    f"OpenCode at {display_url(self.BASE_URL)} runs ollama/{self.opencode_model} on the Ollama it reaches: "
                    f"rae cannot check that it gives the model the {MIN_OPENCODE_CONTEXT:,}-token context OpenCode needs."
                )
            return True
        except (OllamaSetupError, OpenCodeSetupError) as e:
            debug_log(f"OpenCode setup failed: {e}")
            self._report(redact_urls(str(e)), unexpected=False)
            return False
        except Exception as e:
            debug_log(f"Health check failed: {e}")
            self.opencode_ui.error(f"OpenCode at {display_url(self.BASE_URL)} could not be used: {format_error(e)}")
            if is_local_url(self.BASE_URL):
                self.opencode_ui.console.print("\n[dim]RAE can auto-start OpenCode when Node.js and npx are available.[/dim]")
            return False

    async def _open_session(self, client: httpx.AsyncClient) -> str:
        """The run's OpenCode session: the saved one when resuming (the server keeps sessions on disk), else a new one.

        The session asks for no permissions of its own: what the user's OpenCode config denies stays denied, and
        what it would ask about is granted request by request, as rae always did.
        """
        if self.resume_session:
            sid = str(self.resume_session)
            info = opencode_data(await opencode_request(client, "GET", f"/api/session/{sid}"))
            self._baselines[sid] = _usage_of(info)
            await self._known_subagents(client, sid)
            # A follow-up uses the model chosen now, as a new run would.
            (await opencode_request(client, "POST", f"/api/session/{sid}/model", json={"model": self._model_ref()})).raise_for_status()
        else:
            body: dict[str, Any] = {"model": self._model_ref()}
            if self._location:
                body["location"] = {"directory": self._location["location[directory]"]}
            info = opencode_data(await opencode_request(client, "POST", "/api/session", json=body))
            sid = str(info["id"])
        directory = _dict(info.get("location")).get("directory")
        if directory:
            self._directory = str(directory)
        self._record_session(sid)
        return sid

    mcp_name: str | None = None
    """The browser server registered for this session, removed when it ends."""

    def _get_opencode_mcp_config(self) -> dict | None:
        """The run's browser server, as OpenCode 2 registers a local MCP server; engineer mode has none."""
        return None

    async def _register_browser(self, client: httpx.AsyncClient) -> None:
        """Registers the run's browser server, which OpenCode connects at once; raises unless it ends up connected."""
        config = self._get_opencode_mcp_config()
        if config is None or not self.mcp_name:
            return
        startup = _dict(config.get("timeout")).get("startup", 30_000) / 1000
        response = await opencode_request(
            client, "PUT", f"/api/experimental/mcp/{self.mcp_name}", params=self._location, json={"config": config}, timeout=startup + 30
        )
        if response.status_code == 404:
            raise RuntimeError(self._untested("OpenCode has no route to add an MCP server"))
        response.raise_for_status()
        deadline = time.monotonic() + startup
        while True:
            servers = opencode_data(await opencode_request(client, "GET", "/api/mcp", params=self._location))
            server = next((item for item in servers if isinstance(item, dict) and item.get("name") == self.mcp_name), None)
            status = _dict(server.get("status") if isinstance(server, dict) else None)
            state = status.get("status")
            if state == "connected":
                return
            if state != "pending" or time.monotonic() >= deadline:
                raise RuntimeError(f"{state or 'not listed'}: {status.get('error') or 'no details'}")
            await asyncio.sleep(0.5)

    async def _remove_browser(self) -> None:
        if not self.mcp_name:
            return
        async with self._client(5.0) as client:
            name = self.mcp_name
            failure = await _cleanup(partial(client.delete, f"/api/experimental/mcp/{name}", params=self._location))
        if failure:
            self.opencode_ui.compatibility_warning(
                f"rae could not remove the browser server {name} from OpenCode ({failure}): "
                "later sessions on that server keep its tools until it restarts."
            )
        else:
            debug_log(f"Removed MCP server: {name}")

    async def analyze_and_generate(self) -> dict[str, Any] | None:
        """Run the reverse engineering analysis with OpenCode."""
        self.opencode_ui.header(self.run_id, self.prompt, self.opencode_model, self.sdk, mode=self.mode)
        self.opencode_ui.start_analysis()

        if not self._browser_ready():
            return None

        system_prompt, user_message = self._run_prompts()
        opening = await self._opening_message(user_message)
        if not opening:
            return {}
        combined_prompt = self._first_message(system_prompt, opening)

        event_task: asyncio.Task | None = None
        finished: dict[str, Any] | None = None
        try:
            async with self._client() as client:
                if not await self._prepare_server(client):
                    return None

                self._session_id = await self._open_session(client)
                self.opencode_ui.session_created(self._session_id)

                try:
                    await self._register_browser(client)
                except Exception as e:
                    self._report(redact_urls(f"Failed to register MCP server: {e}"))
                    return None

                # The stream is open before the prompt goes, so no event of the turn is missed.
                connected = asyncio.Event()
                event_task = asyncio.create_task(self._stream_events(client, connected))
                try:
                    waiter = asyncio.create_task(connected.wait())
                    try:
                        while True:
                            wait_budget = max(CONNECT_WAIT, self._stream_retry_until - time.monotonic() + CONNECT_WAIT)
                            await asyncio.wait({event_task, waiter}, timeout=wait_budget, return_when=asyncio.FIRST_COMPLETED)
                            if event_task.done() or connected.is_set() or time.monotonic() >= self._stream_retry_until:
                                break
                    finally:
                        waiter.cancel()
                        await asyncio.wait({waiter}, timeout=1.0)
                    if event_task.done() or not connected.is_set():
                        raise RuntimeError(self._last_error or f"OpenCode's event stream did not connect within {CONNECT_WAIT:.0f}s.")

                    try:
                        # Not retried: a gateway error can come after OpenCode queued the prompt, and a second one
                        # would run the agent twice.
                        response = await client.post(f"/api/session/{self._session_id}/prompt", json={"text": combined_prompt})
                    except (httpx.TransportError, asyncio.CancelledError, KeyboardInterrupt):
                        self._prompted = True  # it may have reached OpenCode all the same
                        raise
                    response.raise_for_status()  # refused: nothing started, nothing to stop
                    self._prompted = True
                    self._prompt_id = str(_dict(opencode_data(response)).get("id") or "") or None
                    self._failed()  # its cancellation may have come in already: then it started nothing to stop
                    # Its delivery, even its end, may have come in before this answer.
                    self._settle_at = time.monotonic()
                    lines_now = self._lines
                    if lines_now is not None:
                        lines_now.put_nowait("")
                    await event_task
                finally:
                    if not event_task.done():
                        event_task.cancel()
                        await asyncio.wait({event_task}, timeout=2.0)
                    self.opencode_ui.stop_streaming()

                if self._last_error:
                    # The prompt may have been accepted after the stream had already failed.
                    await self._abandon()
                    with contextlib.suppress(TimeoutError):  # what the last calls cost can come in after the stop
                        await asyncio.wait_for(self._final_usage(client), timeout=10.0)
                    if self._over_budget():
                        self._last_error = self._budget_error()
                    self._report(self._last_error)
                    self._failure_hint(self._last_error)
                    return None

                await self._final_usage(client)
                if self._over_budget():
                    self._report(self._budget_error())
                    return None
                try:
                    details = _dict(opencode_data(await client.get(f"/api/session/{self._session_id}")))
                    model = _dict(details.get("model"))
                    if model.get("providerID") and model.get("id"):
                        self.opencode_ui.model_info(str(model["providerID"]), str(model["id"]))
                except (httpx.HTTPError, OpenCodeSetupError, ValueError) as e:
                    debug_log(f"Session model unknown: {e}")

            script_path = str(self.scripts_dir / self._get_client_filename())
            self.opencode_ui.session_summary(self.usage_metadata)
            local_path = str(self.local_scripts_dir / self._get_client_filename()) if self.local_scripts_dir else None
            self.opencode_ui.success(script_path, local_path)

            finished = {
                "script_path": script_path,
                "usage": dict(self.usage_metadata),
                "session_id": self._session_id,
            }
            self.message_store.save_result(finished)
            return finished

        except (asyncio.CancelledError, KeyboardInterrupt) as exc:
            await self._stopped(event_task)
            exc.partial_result = None  # type: ignore[union-attr]  # one turn, not finished
            raise

        except httpx.HTTPStatusError as e:
            await self._abandon()
            path = e.request.url.path
            error_msg = format_error(e)
            if e.response.status_code == 404:
                error_msg = f"{self._untested(f'OpenCode answered 404 to {e.request.method} {path}')}\n{error_msg}"
            debug_log(f"HTTPStatusError in analyze_and_generate: {error_msg}")
            self._report(error_msg)
            return None

        except httpx.ConnectError as e:
            await self._abandon()
            error_msg = format_error(e)
            debug_log(f"ConnectError in analyze_and_generate: {error_msg}")
            self.opencode_ui.error(error_msg)
            self.message_store.save_error(f"Connection error: {error_msg}")
            return None

        except Exception as e:
            await self._abandon()
            error_msg = format_error(e)
            debug_log(f"Exception in analyze_and_generate: {error_msg}")
            self._report(error_msg)
            self._failure_hint(error_msg)
            return None

        finally:
            for task in self._form_tasks:
                task.cancel()
            if self._cleanup is not None:
                await asyncio.shield(self._cleanup)
            # The session's browser server goes with the session, however it ended: a reused OpenCode
            # server would otherwise keep offering its tools to later sessions.
            try:
                await self._remove_browser()
            except Exception as e:
                debug_log(f"Failed to remove MCP server: {e}")
            except (asyncio.CancelledError, KeyboardInterrupt) as exc:
                exc.partial_result = finished  # type: ignore[union-attr]  # stopped while cleaning up: the run had finished
                raise

    async def _stream_events(self, client: httpx.AsyncClient, connected: asyncio.Event) -> None:
        """Follows OpenCode's events until the turn ends; the reason it failed, if it did, is in ``_last_error``.

        A failure here leaves the prompt running on the server, so the run's sessions are interrupted.
        """
        self.opencode_ui.start_streaming()
        self._last_activity = time.monotonic()
        self._connected = connected
        try:
            started = time.monotonic()
            attempt = 1
            while True:
                self._attempts = max(self._attempts, attempt)
                async with client.stream("GET", "/api/event", params=self._location, timeout=None) as response:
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
                        self._lines = lines
                        reader = asyncio.create_task(_read_lines(response, lines, self._arrived))
                        try:
                            while True:
                                # A check falls due even under a steady flow of other sessions' events.
                                if self._next_check() <= 0:
                                    if await self._turn_over(client):
                                        if self._last_error:
                                            break
                                        return
                                    continue
                                try:
                                    line = await asyncio.wait_for(lines.get(), timeout=max(self._next_check(), 0.001))
                                except TimeoutError:
                                    continue
                                if isinstance(line, BaseException):
                                    raise line
                                if line is None:
                                    if self._settle_at is not None and await self._quiet_twice(client):
                                        return  # the turn was over: OpenCode says nothing of the run still works
                                    self._last_error = self._last_error or "OpenCode closed its event stream before the turn ended."
                                    break
                                if await self._take(client, line):
                                    if self._last_error:
                                        break
                                    return
                        finally:
                            reader.cancel()
                            await asyncio.wait({reader}, timeout=1.0)
                        break
                self._stream_retry_until = time.monotonic() + retry_delay
                try:
                    await asyncio.sleep(retry_delay)
                finally:
                    self._stream_retry_until = 0.0
                attempt += 1
        except httpx.HTTPStatusError as e:
            attempts, elapsed = retry_stats(e.response)
            suffix = f" after {attempts} attempts ({elapsed:.1f}s)" if attempts > 1 else ""
            self._last_error = self._untested(f"OpenCode refused its event stream (HTTP {e.response.status_code}){suffix}")
        except httpx.HTTPError as e:
            self._last_error = format_error(e)
            debug_log(f"Event stream failed: {self._last_error}")
        # A budget can run out before OpenCode has answered the prompt it is already working on.
        if self._prompted or self.budget_exceeded:
            await self._stop_work()

    def _arrived(self, item: str | BaseException | None) -> None:
        """Notes, as the stream delivers them, the lines that can end the turn: its failure, the session's executions,
        and refusals retried in a session of the run's, a subagent announced on the way included."""
        if isinstance(item, BaseException) or (isinstance(item, str) and '"session.execution.' in item and f'"{self._session_id}"' in item):
            self._pending_ends.append(item)
        elif isinstance(item, str) and ('"session.created"' in item or '"session.retry.scheduled"' in item):
            try:
                event = json.loads(item[5:].strip())
            except json.JSONDecodeError:
                return
            if not isinstance(event, dict):
                return
            data = _dict(event.get("data"))
            sid, parent = str(data.get("sessionID") or ""), data.get("parentID")
            if event.get("type") == "session.created" and parent and (self._is_ours(parent) or parent in self._arriving):
                self._arriving.add(sid)
            elif event.get("type") == "session.retry.scheduled" and (self._is_ours(sid) or sid in self._arriving):
                if _refused(_dict(data.get("error"))):
                    self._pending_ends.append(item)

    async def _take(self, client: httpx.AsyncClient, line: str) -> bool:
        """One line of the event stream; True once the turn has to end now."""
        if self._pending_ends and self._pending_ends[0] is line:
            self._pending_ends.popleft()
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
        return isinstance(kind, str) and isinstance(data, dict) and await self._on_event(client, kind, data)

    async def _drain(self, client: httpx.AsyncClient) -> bool:
        """Takes the events that were in when it started, which the checks just made may not have accounted for; True
        once the turn has to end now. Events coming in meanwhile wait: a busy stream cannot keep the turn open."""
        lines = self._lines
        if lines is None:
            return False
        for _ in range(lines.qsize()):
            line = lines.get_nowait()
            if isinstance(line, BaseException):
                raise line
            if line is None:
                lines.put_nowait(None)  # the stream's end, always its last item: the loop's to see
                return False
            if await self._take(client, line):
                return True
        return False

    def _next_check(self) -> float:
        """Seconds until the stream's silence, or a quiet turn, has to be looked at; 0 or less once due."""
        due = self._last_activity + self.silence_limit
        if self._settle_at is not None:
            due = min(due, self._settle_at)
        return due - time.monotonic()

    async def _turn_over(self, client: httpx.AsyncClient) -> bool:
        """Called when a check is due: True once the turn has ended, well or not.

        A turn is over when OpenCode twice says that nothing of the run works any more, with no event of the run in
        between: an agent whose subagent or background command reports back starts again a moment after it stopped.
        """
        now = time.monotonic()
        if self._failed():
            return True
        if self._settle_at is not None and now >= self._settle_at:
            working = await self._still_working(client)
            if self._last_error:
                return True
            if working:
                self._idle_since = None
            elif self._idle_since is not None:
                # What came in while OpenCode was asked: the run may have gone on, or failed, since it answered.
                if await self._drain(client):
                    return True
                # An execution's end, or the stream's failure, still in the queue goes first.
                if self._idle_since is not None and not self._pending_ends:
                    self.opencode_ui.session_status("idle")
                    return True
            else:
                self._idle_since = now
            self._settle(keep=True)
        if self._form_tasks:
            self._last_activity = now  # the user is answering the agent's question
        elif now - self._last_activity >= self.silence_limit:
            silent = now - self._last_activity
            attempts = max(self._attempts, 1)
            self._last_error = (
                f"OpenCode sent nothing for {_format_duration(silent)} after {attempts} "
                f"{'attempt' if attempts == 1 else 'attempts'}; the turn was stopped."
            )
            return True
        return False

    def _settle(self, keep: bool = False) -> None:
        """Starts or stops the wait that ends a turn whose sessions have all gone quiet; ``keep`` starts it again
        after a check that found the run still working."""
        quiet = (
            self._own_outcome() == "succeeded"
            and not self._running
            and not self._inbox
            and not any(status == "running" for status in self._jobs.values())
        )
        if not quiet:
            self._settle_at = None
        elif keep or self._settle_at is None or self._settle_at > time.monotonic():
            self._settle_at = time.monotonic() + SETTLE

    async def _quiet_twice(self, client: httpx.AsyncClient) -> bool:
        """With no stream left to watch: whether OpenCode says nothing of the run works, twice, a settle apart. True
        too when it cannot say, with ``_last_error`` saying why."""
        working = await self._still_working(client)
        if self._last_error or working:
            return bool(self._last_error)
        await asyncio.sleep(SETTLE)
        working = await self._still_working(client)
        return bool(self._last_error) or not working

    def _prompt_delivered(self) -> bool:
        """Whether the agent has this turn's prompt: an execution that ends before that is an earlier turn's."""
        return self._prompt_id is not None and self._prompt_id in self._delivered

    def _own_end(self) -> tuple[str, dict[str, Any]] | None:
        """How the session's execution of this turn's prompt went, once it is over: the last execution event after
        the prompt's delivery, if that one is an end. Events can come in before rae knows the prompt's id."""
        if self._prompt_id is None or self._prompt_id not in self._delivered:
            return None
        after = self._delivered[self._prompt_id]
        last = next((event for event in reversed(self._own_log) if event[0] > after), None)
        if last is None or last[1] == "session.execution.started":
            return None
        return last[1].removeprefix("session.execution."), last[2]

    def _own_outcome(self) -> str | None:
        end = self._own_end()
        return end[0] if end else None

    def _failed(self) -> bool:
        """Records why this turn failed, if it did; True then. Every execution since the prompt's delivery counts:
        rae may learn the prompt's id only after a failed execution and a later one."""
        if self._prompt_id in self._cancelled and self._prompt_id not in self._delivered and not self._stopping:
            self._withdrawn = True
            self._last_error = "OpenCode cancelled the prompt before the agent got it: another client of that server may have done it."
            return True
        after = self._delivered.get(self._prompt_id) if self._prompt_id is not None else None
        if after is None:
            return False
        for seq, kind, data in self._own_log:
            outcome = kind.removeprefix("session.execution.")
            if seq <= after:
                continue
            if outcome == "failed":
                error = _dict(data.get("error"))
                message = str(error.get("message") or "OpenCode could not finish the turn.")
                if _refused(error):
                    self._last_error = redact_urls(f"The provider refused the request: {message}")
                else:
                    status = error.get("status")
                    self._last_error = redact_urls(f"{error.get('type') or 'error'}{f' ({status})' if status else ''}: {message}")
                return True
            if outcome == "interrupted" and not self._stopping:
                self._last_error = f"OpenCode stopped the turn ({redact_urls(str(data.get('reason') or 'no reason given'))})."
                return True
        return False

    async def _running_jobs(self, client: httpx.AsyncClient) -> list[dict[str, Any]]:
        """The background work of the run's session tree: subagents, commands and the rest."""
        params = {"sessionID": str(self._session_id), "descendants": "true", "status": "running"}
        jobs = opencode_data(await client.get("/api/experimental/job", params=params))
        return [job for job in jobs if isinstance(job, dict)] if isinstance(jobs, list) else []

    async def _still_working(self, client: httpx.AsyncClient) -> bool:
        """Whether anything of the run still works: the prompt not taken yet, a session of the run active, or a job
        running under it. A server that cannot say counts as still working: the silence limit ends the turn if it
        never answers."""
        if not self._prompt_delivered():
            return True
        self._unknown_now = False
        try:
            active = opencode_data(await client.get("/api/session/active"))
            if await self._running_jobs(client):
                return self._known(True)
            # A finished job's result waits in the agent's inbox, and starts it again once delivered.
            if opencode_data(await client.get(f"/api/session/{self._session_id}/inbox")):
                return self._known(True)
        except httpx.HTTPStatusError as e:
            status, request = e.response.status_code, e.request
            if not is_transient_http_status(status):
                self._last_error = self._untested(
                    f"OpenCode answered HTTP {status} to {request.method} {request.url.path}, which rae reads to know when a turn is over"
                ) + "."
                return False
            return self._state_unknown(f"HTTP {status} from {request.method} {request.url.path}")
        except (httpx.HTTPError, OpenCodeSetupError, ValueError) as e:
            return self._state_unknown(str(e) or type(e).__name__)
        if not isinstance(active, dict):
            return self._state_unknown("OpenCode answered GET /api/session/active without a list of active sessions")
        listed = list(active)
        # A session known to be the run's settles it, whatever other session cannot be looked up.
        if any(self._is_ours(sid) for sid in listed):
            return self._known(True)
        for sid in listed:
            if await self._belongs(client, sid, unknown=True):
                return self._known(True)
        return self._known(False)

    def _known(self, working: bool) -> bool:
        """The check's answer; one that could say everything ends the time the run's state has been unknown."""
        if not self._unknown_now:
            self._state_unknown_since = None
        return working

    def _state_unknown(self, reason: str) -> bool:
        """A server that cannot say what runs, for a reason that may pass, counts as still working for a while."""
        self._unknown_now = True
        now = time.monotonic()
        if self._state_unknown_since is None:
            self._state_unknown_since = now
        if now - self._state_unknown_since >= STATE_RETRY_LIMIT:
            self._last_error = f"OpenCode could not say for {STATE_RETRY_LIMIT:.0f}s whether the run still works ({redact_urls(reason)})."
            return False
        debug_log(f"Run state unknown: {reason}")
        return True

    async def _known_subagents(self, client: httpx.AsyncClient, sid: str) -> None:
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
                    self._child_sessions.add(child_id)
                    self._lineage[child_id] = True
                    self._baselines[child_id] = _usage_of(_dict(child))

    def _ours(self) -> set[str]:
        return {str(self._session_id), *self._child_sessions} if self._session_id else set(self._child_sessions)

    async def _belongs(self, client: httpx.AsyncClient, sid: object, unknown: bool = False) -> bool:
        """Whether a session is the run's or descends from it. A subagent reopened in this turn has no new
        ``session.created``, so an unknown session is looked up once, through its parents."""
        if not isinstance(sid, str) or not sid:
            return False
        if self._is_ours(sid):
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
                    return self._state_unknown(f"HTTP {e.response.status_code} from GET /api/session/{current}") if unknown else False
                self._lineage[current] = False  # a session rae may not see is no session of the run
                break
            except (httpx.HTTPError, OpenCodeSetupError, ValueError) as e:
                return self._state_unknown(str(e) or type(e).__name__) if unknown else False
            chain.append((current, info))
            parent = info.get("parentID")
            if not parent or parent in self._lineage:
                ours = bool(parent) and (self._is_ours(parent) or self._lineage.get(str(parent), False))
                break
            if self._is_ours(parent):
                ours = True
                break
            current = str(parent)
        for found, info in chain:
            self._lineage[found] = ours
            if ours:
                self._child_sessions.add(found)
                self._baselines.setdefault(found, _usage_of(info))
        return ours

    async def _on_event(self, client: httpx.AsyncClient, kind: str, data: dict[str, Any]) -> bool:  # noqa: C901 — one branch per event
        """Shows one event of the run's sessions; True once the turn has to end now."""
        if kind == "session.created":
            parent, sid = data.get("parentID"), data.get("sessionID")
            if parent and sid and await self._belongs(client, parent):
                self._child_sessions.add(str(sid))
                self._lineage[str(sid)] = True
            return False
        if kind == "form.created":
            form = _dict(data.get("form"))
            if await self._belongs(client, form.get("sessionID")):
                self._last_activity = time.monotonic()
                task = asyncio.create_task(self._answer_form(client, form))
                self._form_tasks.add(task)
                task.add_done_callback(self._form_tasks.discard)
            return False
        if kind == "experimental.job.updated":
            info = _dict(data.get("info"))
            # Any background job, a subagent or a command, reports back to its session, which then starts again.
            if await self._belongs(client, info.get("sessionID")):
                self._jobs[str(info.get("id"))] = str(info.get("status"))
                self._last_activity = time.monotonic()
                self._idle_since = None
                self._settle()
            return False
        if not kind.startswith(_SESSION_EVENTS) or not await self._belongs(client, data.get("sessionID")):
            return False

        sid = str(data["sessionID"])
        own = sid == self._session_id
        self._last_activity = time.monotonic()
        self._idle_since = None
        self._state_unknown_since = None  # the server reports the run's work: a failure to say it before is over
        # A subagent's tool calls and usage belong to the run; its text is the subagent talking to the agent.
        if kind == "session.text.delta" and own:
            key = f"{data.get('assistantMessageID')}:{data.get('ordinal')}"
            delta = str(data.get("delta") or "")
            self._texts[key] = self._texts.get(key, "") + delta
            self.opencode_ui.update_text(self._texts[key], delta, part_id=key)
        elif kind == "session.text.ended" and own:
            key = f"{data.get('assistantMessageID')}:{data.get('ordinal')}"
            text = str(data.get("text") or self._texts.get(key, ""))
            self._texts[key] = text
            self.opencode_ui.update_text(text, None, part_id=key)
            if len(text) > 50:
                self.message_store.save_thinking(text)
        elif kind == "session.tool.input.started":
            self._tool_names[str(data.get("id"))] = str(data.get("name") or "tool")
        elif kind == "session.tool.called":
            name = self._tool_names.get(str(data.get("id")), "tool")
            tool_input = _dict(data.get("input"))
            self.opencode_ui.tool_start(name, tool_input, call_id=str(data.get("id")))
            self.message_store.save_tool_start(name, tool_input)
        elif kind == "session.tool.success":
            name = self._tool_names.get(str(data.get("id")), "tool")
            output = _content_text(data.get("content"))
            self.opencode_ui.tool_result(name, False, output, call_id=str(data.get("id")))
            self.message_store.save_tool_result(name, False, output)
        elif kind == "session.tool.failed":
            name = self._tool_names.get(str(data.get("id")), "tool")
            error = _dict(data.get("error"))
            output = redact_urls(str(error.get("message") or _content_text(data.get("content")) or "Tool error"))
            self.opencode_ui.tool_result(name, True, output, call_id=str(data.get("id")))
            self.message_store.save_tool_result(name, True, output)
        elif kind == "session.usage.updated":
            self._session_totals[sid] = _usage_of(data)
            self._update_usage()
            if self._over_budget():
                self._last_error = self._budget_error()
                return True
        elif kind == "session.retry.scheduled":
            error = _dict(data.get("error"))
            message = str(error.get("message") or "")  # what decides; only redacted copies are shown and kept
            attempt = int(data.get("attempt") or 1)
            self._attempts = max(self._attempts, attempt)
            self.opencode_ui.session_retry(attempt, redact_urls(message))
            # A subagent refused for lack of credit leaves the run waiting on it just the same.
            if _refused(error):
                self._last_error = redact_urls(f"The provider refused the request: {message}")
                return True
        elif kind == "permission.asked" and data.get("id"):
            # What the user's config would ask about is granted for this once only.
            action = str(data.get("action") or "permission")
            resources = data.get("resources")
            resources = resources if isinstance(resources, list) else []
            self.opencode_ui.permission_requested(action, ", ".join(map(str, resources)) or action)
            response = await opencode_request(client, "POST", f"/api/session/{sid}/permission/{data['id']}/reply", json={"decision": "once"})
            if not 200 <= response.status_code < 300:
                self._last_error = f"Permission approval failed for {action}: OpenCode returned HTTP {response.status_code}."
                return True
            self.opencode_ui.permission_approved(action)
        elif kind == "session.compaction.ended" and own:
            self.opencode_ui.session_compacted()
        elif kind == "session.inbox.enqueued":
            self._inbox.add(str(data.get("inboxID")))
        elif kind in ("session.inbox.delivered", "session.inbox.cancelled"):
            self._inbox.discard(str(data.get("inboxID")))
            if kind == "session.inbox.delivered" and own:
                self._seq += 1
                self._delivered[str(data.get("inboxID"))] = self._seq
            elif own:
                self._cancelled.add(str(data.get("inboxID")))
                if self._failed():
                    return True
        elif kind.startswith("session.execution."):
            if kind == "session.execution.started":
                self._running.add(sid)
            else:
                self._running.discard(sid)
            if own:
                self._seq += 1
                self._own_log.append((self._seq, kind, data))
                if self._failed():
                    return True
        self._settle()
        return False

    def _update_usage(self) -> None:
        """The turn's usage: what the run's sessions report, less what each had before this turn. Left unknown, not zero,
        while none has reported any."""
        if not self._session_totals:
            return
        totals = dict.fromkeys(("input", "output", "reasoning", "cache_read", "cache_write", "cost"), 0.0)
        for sid, usage in self._session_totals.items():
            before = self._baselines.get(sid, {})
            for key in totals:
                totals[key] += max(usage.get(key, 0.0) - before.get(key, 0.0), 0.0)

        # A zero API cost is estimated only for a model with known prices: free models
        # (opencode/big-pickle) and local Ollama ones really cost nothing.
        from ..pricing import calculate_cost, get_model_pricing

        model_id = self._model_ref()["id"]
        cost = totals["cost"]
        if cost == 0 and (totals["input"] or totals["output"]) and get_model_pricing(model_id) is not None:
            cost = calculate_cost(
                model_id=model_id,
                input_tokens=int(totals["input"]),
                output_tokens=int(totals["output"]),
                cache_creation_tokens=int(totals["cache_write"]),
                cache_read_tokens=int(totals["cache_read"]),
                reasoning_tokens=int(totals["reasoning"]),
            )
        self.usage_metadata.update(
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

    async def _final_usage(self, client: httpx.AsyncClient) -> None:
        """The sessions' own totals once the turn is over: usage can be reported after an execution ends."""
        for sid in sorted(self._ours()):
            try:
                self._session_totals[sid] = _usage_of(_dict(opencode_data(await opencode_request(client, "GET", f"/api/session/{sid}"))))
            except (httpx.HTTPError, OpenCodeSetupError, ValueError) as e:
                debug_log(f"Usage of {sid} unknown: {e}")
        self._update_usage()

    async def _answer_form(self, client: httpx.AsyncClient, form: dict[str, Any]) -> None:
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
            async with self._asking:
                answers = await self._ask_user_questions(questions)
            answer = {field["key"]: _form_value(field, answers.get(q["question"], "")) for field, q in zip(askable, questions, strict=True)}
            response = await opencode_request(client, "POST", f"{route}/reply", json={"answer": answer})
            if response.status_code >= 400:
                await client.delete(route)
        except httpx.HTTPError as e:
            debug_log(f"Form {form_id} could not be answered: {e}")
            try:
                await client.delete(route)
            except httpx.HTTPError:
                pass

    async def _stopped(self, event_task: asyncio.Task | None) -> None:
        """A run stopped from rae: its text ends, its event stream stops updating the UI, and OpenCode stops working."""
        self._stopping = True
        self.opencode_ui.stop_streaming()
        if event_task is not None:
            event_task.cancel()
        if self._prompted:
            await self._stop_work()

    async def _abandon(self) -> None:
        """A turn that failed on rae's side once the prompt was sent: OpenCode would go on working without it."""
        if self._prompted:
            await self._stop_work()

    async def _stop_work(self) -> None:
        """Stops all the run's work, once per turn, in a task of its own that a second stop cannot cut short. A prompt
        cancelled before delivery started nothing: there is nothing to stop."""
        if self._withdrawn:
            return
        if self._cleanup is None:
            self._cleanup = asyncio.create_task(self._stop_all())
        await asyncio.shield(self._cleanup)

    async def _stop_all(self) -> None:
        """The prompt if it is still queued, the sessions first so that no more work starts, the background jobs an
        interrupted session leaves running, then a second look for jobs started meanwhile."""
        try:
            async with self._client(5.0) as client:
                await self._cancel_prompt(client)
                interrupted: set[str] = set()
                await self._interrupt(client, set(self._ours()), interrupted)
                tried: set[str] = set()
                for last in (False, True):
                    running = await self._jobs_to_cancel(client, warn=last)
                    new = [job for job in running if job.get("id") and str(job["id"]) not in tried]
                    tried |= {str(job["id"]) for job in new}
                    await asyncio.gather(*(self._cancel_job(client, str(job["id"])) for job in new))
                    await self._interrupt(client, {str(job["sessionID"]) for job in new if job.get("sessionID")}, interrupted)
        except Exception as e:
            debug_log(f"Interrupt failed: {e}")

    async def _interrupt(self, client: httpx.AsyncClient, sessions: set[str], done: set[str]) -> None:
        async def one(sid: str) -> None:
            failure = await _cleanup(partial(client.post, f"/api/session/{sid}/interrupt"))
            if failure:
                self.opencode_ui.compatibility_warning(f"rae could not interrupt OpenCode session {sid} ({failure}): it may go on working.")

        todo = sorted(sessions - done)
        done.update(todo)
        await asyncio.gather(*(one(sid) for sid in todo))

    async def _cancel_job(self, client: httpx.AsyncClient, job_id: str) -> None:
        failure = await _cleanup(partial(client.post, f"/api/experimental/job/{job_id}/cancel"))
        if failure:
            self.opencode_ui.compatibility_warning(
                f"rae could not cancel background job {job_id} of the run in OpenCode ({failure}): it may still be running there."
            )

    async def _jobs_to_cancel(self, client: httpx.AsyncClient, *, warn: bool) -> list[dict[str, Any]]:
        """The run's running jobs as OpenCode lists them; those its events reported when it cannot list them."""
        failure = ""
        for attempt in range(2):
            if attempt:
                await asyncio.sleep(CLEANUP_RETRY)
            try:
                return await self._running_jobs(client)
            except httpx.HTTPStatusError as e:
                failure = f"HTTP {e.response.status_code}"
                if not is_transient_http_status(e.response.status_code):
                    break
            except (httpx.HTTPError, OpenCodeSetupError, ValueError) as e:
                failure = redact_urls(str(e) or type(e).__name__)
        if warn:
            self.opencode_ui.compatibility_warning(
                f"rae could not list the run's background jobs in OpenCode ({failure}): it cancels the ones it heard of."
            )
        return [{"id": job_id} for job_id, status in self._jobs.items() if status == "running"]

    async def _cancel_prompt(self, client: httpx.AsyncClient) -> None:
        """Takes this turn's prompt out of the session's inbox when the agent has not got it, so that no later turn
        runs it. Only its id names it: without one, nothing is taken out, as another client may have queued the same."""
        sid = self._session_id
        if not sid or (self._prompt_id is not None and self._prompt_id in self._delivered):
            return
        if self._prompt_id is None:
            self.opencode_ui.compatibility_warning(
                "rae stopped before OpenCode said which inbox item its prompt became, so the session may still run it: "
                "check its inbox before resuming it."
            )
            return
        failure = await _cleanup(partial(client.delete, f"/api/session/{sid}/inbox/{self._prompt_id}"))
        if failure:
            self.opencode_ui.compatibility_warning(
                f"rae could not take its prompt out of the OpenCode session's inbox ({failure}): the session may still run it."
            )

    def _is_ours(self, session_id: object) -> bool:
        """The run's session or one of its subagents'."""
        return session_id == self._session_id or session_id in self._child_sessions


def _refused(error: dict[str, Any]) -> bool:
    """A refusal that waiting cannot fix, lack of credit or quota: by its type, its words, or an error code a URL in it
    carries. The rest of a URL, its other query values included, is the request's own."""
    if error.get("type") == "provider.free-limit":
        return True
    message = str(error.get("message") or "")
    words, codes, at = [], [], 0
    for start, end in url_spans(message):
        words.append(message[at:start])
        try:
            query = urlsplit(message[start:end]).query
        except ValueError:
            query = ""
        codes += [value for name, value in parse_qsl(query) if name.casefold() in _ERROR_CODE_PARAMS]
        at = end
    words.append(message[at:])
    return bool(OUT_OF_CREDIT.search(" ".join(["".join(words), *codes])))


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


async def _read_lines(
    response: httpx.Response, lines: asyncio.Queue[str | BaseException | None], arrived: Callable[[str | BaseException | None], None]
) -> None:
    """Puts each line of a stream in the queue, then None at its end, or the error that ended it."""
    try:
        async for line in response.aiter_lines():
            arrived(line)
            lines.put_nowait(line)
    except Exception as e:  # noqa: BLE001  # handed to the reader of the queue
        arrived(e)
        lines.put_nowait(e)
        return
    lines.put_nowait(None)


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _usage_of(record: dict[str, Any]) -> dict[str, float]:
    """A session's usage so far, from its info or a usage event."""
    tokens = _dict(record.get("tokens"))
    cache = _dict(tokens.get("cache"))

    def number(value: object) -> float:
        return float(value) if isinstance(value, int | float) else 0.0

    return {
        "input": number(tokens.get("input")),
        "output": number(tokens.get("output")),
        "reasoning": number(tokens.get("reasoning")),
        "cache_read": number(cache.get("read")),
        "cache_write": number(cache.get("write")),
        "cost": number(record.get("cost")),
    }


def _content_text(content: object) -> str:
    """The text of a tool's result; files it returned are named."""
    if not isinstance(content, list):
        return ""
    parts = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(str(item.get("text") or ""))
        elif isinstance(item, dict) and item.get("type") == "file":
            parts.append(f"[{item.get('name') or item.get('uri') or 'file'}]")
    return "\n".join(parts)


def _questions(form: dict[str, Any], fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One question per field, each worded differently: the answers come back keyed by the question."""
    questions: list[dict[str, Any]] = []
    seen: set[str] = set()
    for field in fields:
        # A field's title is a short header; its description, when there is one, is the question itself.
        text = str(field.get("description") or field.get("title") or form.get("title") or field["key"])
        base, n = text, 2
        while text in seen:
            text, n = f"{base} ({n})", n + 1
        seen.add(text)
        options = [o for o in field.get("options") or [] if isinstance(o, dict) and o.get("label")]
        questions.append(
            {
                "question": text,
                "header": str(field.get("title") or form.get("title") or ""),
                "options": [{"label": str(o["label"]), "description": str(o.get("description") or "")} for o in options],
                "multiSelect": field.get("type") == "multiselect",
            }
        )
    return questions


def _form_value(field: dict[str, Any], answer: str) -> str | list[str]:
    """An answer in the field's terms: an option's value for its label, a list for a multiselect.

    The answers to a multiselect come back as one string of labels joined by commas, and a label may hold a comma
    itself, so the options are found by their labels, the longest first.
    """
    options = [(str(o.get("label")), str(o.get("value"))) for o in field.get("options") or [] if isinstance(o, dict) and o.get("label")]
    by_label = dict(options)
    if field.get("type") != "multiselect":
        return by_label.get(answer, answer or NON_INTERACTIVE_ASK_USER_MESSAGE)
    rest, chosen = f", {answer},", []
    for label, value in sorted(options, key=lambda option: len(option[0]), reverse=True):
        marker = f", {label},"
        if marker in rest:
            at = rest.index(marker)
            chosen.append((at, value))
            # Masked in place: the positions of the other labels, and the comma two labels share, stay.
            rest = rest[:at] + "," + "\0" * (len(marker) - 2) + "," + rest[at + len(marker) :]
    extra = [part.strip() for part in rest.replace("\0", "").split(",") if part.strip()] if field.get("custom") else []
    return [value for _, value in sorted(chosen)] + extra


def run_opencode_engineering(
    run_id: str,
    har_path: Path,
    prompt: str,
    model: str | None = None,
    additional_instructions: str | None = None,
    output_dir: str | None = None,
    verbose: bool = True,
    opencode_provider: str | None = None,
    opencode_model: str | None = None,
) -> dict[str, Any] | None:
    """Synchronous wrapper for OpenCode reverse engineering."""
    engineer = OpenCodeEngineer(
        run_id=run_id,
        har_path=har_path,
        prompt=prompt,
        model=model,
        additional_instructions=additional_instructions,
        output_dir=output_dir,
        verbose=verbose,
        opencode_provider=opencode_provider,
        opencode_model=opencode_model,
    )
    return asyncio.run(engineer.analyze_and_generate())
