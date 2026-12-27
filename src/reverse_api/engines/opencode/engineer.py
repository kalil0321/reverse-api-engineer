"""OpenCode as an engine: rae drives an OpenCode 2 server over its HTTP API.

One call runs one turn: rae opens (or reopens) a session, registers the run's browser server, sends the prompt and
follows the server's event stream until the session's execution ends.
"""

import asyncio
import contextlib
import json
import time
from collections import deque
from functools import partial
from pathlib import Path
from typing import Any

import httpx2 as httpx
from rich.markup import escape

from ...config import DEFAULT_OPENCODE_MODEL, DEFAULT_OPENCODE_PROVIDER
from ...ui.opencode import OpenCodeUI
from ..base import BaseEngineer
from ..ollama.opencode import opencode_ollama_env, validate_opencode_ollama_provider
from ..ollama.runtime import MIN_OPENCODE_CONTEXT, OllamaProviderSetup, OllamaSetupError, prepare_ollama_model
from .catalog import opencode_model_reference, validate_opencode_model
from .client import (
    opencode_client,
    opencode_data,
    opencode_location,
    opencode_request,
)
from .events import _dict, debug_log, format_error, usage_of
from .managed import manages, stop_managed_opencode_server
from .masking import answer_for, check_masking, masking_env
from .redact import redact_urls
from .sandbox import OpenCodeSandbox, free_address
from .server import ensure_opencode_server
from .sessions import SessionTracker
from .settings import TESTED_OPENCODE_VERSION, OpenCodeSetupError, opencode_base_url, opencode_silence_limit
from .stopping import TurnStop, _cleanup
from .stream import TurnStream
from .urls import display_url, is_local_url

# A turn has no time limit, only a limit on silence: OpenCode sends events while the agent works.
SILENCE_LIMIT = 600.0
CONNECT_WAIT = 10.0
# How long rae waits for the configured model on a server already running; one it just started gets three times as
# long, as its providers list their models over the first seconds.
MODEL_WAIT = 5.0


class OpenCodeEngineer(BaseEngineer):
    """Uses OpenCode AI to analyze HAR files and generate Python API scripts."""

    BASE_URL = "http://127.0.0.1:4096"
    masks_commands = True  # on a server rae starts; the run says so on another one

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

        from ...repl.ledger import active
        from ...repl.opencode import OpenCodeLedgerUI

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
        self._tool_names: dict[str, str] = {}  # call id -> tool, named before the call's input is complete
        self._tool_inputs: dict[str, dict[str, Any]] = {}  # what a sandboxed run judges a tool by
        self._sandbox: OpenCodeSandbox | None = None
        self._baselines: dict[str, dict[str, float]] = {}  # usage a session had before this turn
        self._running: set[str] = set()  # the run's sessions in the middle of an execution
        self._jobs: dict[str, str] = {}  # the run's background subagent jobs and their status
        self._inbox: set[str] = set()  # messages queued for the run's sessions, not delivered yet
        self._own_log: list[tuple[int, str, dict[str, Any]]] = []  # the session's executions starting and ending, in order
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
        self._stream_retry_until = 0.0
        self._lines: asyncio.Queue[str | BaseException | None] | None = None
        self._idle_since: float | None = None  # when OpenCode first said the run had stopped working
        self._stopping = False
        self._form_tasks: set[asyncio.Task] = set()
        self._asking = asyncio.Lock()  # the session shows one question at a time
        self.stream = TurnStream(self)
        self.sessions = SessionTracker(self)
        self.stopping = TurnStop(self)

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

            if self._sandbox:
                offered = json.loads(env_overrides.get("OPENCODE_CONFIG_CONTENT") or "{}").get("providers") or {}
                ollama = {name: provider for name, provider in offered.items() if name == "ollama"}
                env_overrides = await asyncio.to_thread(self._sandbox.server_env, ollama)
            if self.privacy:
                answer_for(self.privacy)
                env_overrides = masking_env(env_overrides)
            server = await ensure_opencode_server(client, base_url=self.BASE_URL, env_overrides=env_overrides, own=self._sandbox is not None)
            self._server_version = str(server.health.get("version") or "")
            if self._sandbox:
                loaded = await opencode_request(client, "GET", "/api/config", params=self._location)
                loaded.raise_for_status()
                self._sandbox.check(loaded.json())
            if self.resume_session:
                # A reopened session works in its own directory, whose OpenCode config decides its models.
                saved = _dict(opencode_data(await opencode_request(client, "GET", f"/api/session/{self.resume_session}")))
                self._directory = str(_dict(saved.get("location")).get("directory") or "") or None
            if self.privacy and manages(self.BASE_URL):
                await check_masking(client, self._location)
            elif self.privacy:
                self.opencode_ui.compatibility_warning(
                    f"credentials are hidden from the model, except in what its own commands read: rae did not start the OpenCode at "
                    f"{display_url(self.BASE_URL)}. Stop that server and rae starts one that hides them there too."
                )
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
                model_info=self.sessions.model_info,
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
            self._baselines[sid] = usage_of(info)
            await self.sessions.known_subagents(client, sid)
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

    def _let_go(self) -> None:
        for file in answer_for(None):
            why = "rae could not check this OpenCode output, which may hold credentials:"
            self.ui.console.print(f"  [yellow]{why}[/yellow] {escape(str(file))}")
        if self._sandbox:
            stop_managed_opencode_server()
            self._sandbox.end()

    def _hold(self) -> None:
        """A sandboxed run gets a server of its own: one already running would do as its own settings say."""
        if not self.sandboxed:
            if self.privacy and is_local_url(self.BASE_URL):
                self._directory = str(self.scripts_dir)
            return
        self._get_opencode_mcp_config()  # names the browser server
        self._sandbox = OpenCodeSandbox(self.run_id, [self.scripts_dir], self.work_dir, self._capture_dirs(), self._start_url(), self.mcp_name)
        self._directory = str(self.scripts_dir)
        stop_managed_opencode_server()
        self.BASE_URL = free_address()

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

        self._hold()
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
                event_task = asyncio.create_task(self.stream.read(client, connected))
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
                    self.stream.failed()  # its cancellation may have come in already: then it started nothing to stop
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
                    await self.stopping.abandon()
                    with contextlib.suppress(TimeoutError):  # what the last calls cost can come in after the stop
                        await asyncio.wait_for(self.sessions.final_usage(client), timeout=10.0)
                    if self._over_budget():
                        self._last_error = self._budget_error()
                    self._report(self._last_error)
                    self._failure_hint(self._last_error)
                    return None

                await self.sessions.final_usage(client)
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
            await self.stopping.stopped(event_task)
            exc.partial_result = None  # type: ignore[union-attr]  # one turn, not finished
            raise

        except httpx.HTTPStatusError as e:
            await self.stopping.abandon()
            path = e.request.url.path
            error_msg = format_error(e)
            if e.response.status_code == 404:
                error_msg = f"{self._untested(f'OpenCode answered 404 to {e.request.method} {path}')}\n{error_msg}"
            debug_log(f"HTTPStatusError in analyze_and_generate: {error_msg}")
            self._report(error_msg)
            return None

        except httpx.ConnectError as e:
            await self.stopping.abandon()
            error_msg = format_error(e)
            debug_log(f"ConnectError in analyze_and_generate: {error_msg}")
            self.opencode_ui.error(error_msg)
            self.message_store.save_error(f"Connection error: {error_msg}")
            return None

        except Exception as e:
            await self.stopping.abandon()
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
            finally:
                self._let_go()  # after the browser server, removed through it

    def _prompt_delivered(self) -> bool:
        """Whether the agent has this turn's prompt: an execution that ends before that is an earlier turn's."""
        return self._prompt_id is not None and self._prompt_id in self._delivered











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
