"""Abstract base class for API reverse engineering."""

import asyncio
import os
import shlex
import subprocess
import sys
import threading
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path
from typing import Any

import questionary
from rich.markup import escape

from ..checks.report import REPORT_FILENAME, RunNotes, read_report, shown_error
from ..paths import get_base_output_dir, get_docs_dir, get_history_path, get_scripts_dir
from ..runs.clients import OUTPUT_LANGUAGE_EXTENSIONS
from ..runs.naming import FOLDER_NAME_WAIT, _slugify, generate_folder_name, safe_folder_name
from ..runs.session import SessionManager
from ..runs.sync import FileSyncWatcher, get_available_directory
from ..ui.opencode import OpenCodeUI
from ..ui.terminal import THEME_PRIMARY, THEME_SECONDARY, ClaudeUI
from .messages import MessageStore

DEBUG = os.environ.get("DEBUG", "0") == "1"

# What a run can write beside its client, each named by its setting generate_<name>.
EXTRAS = ("cli", "mcp")
# The languages whose client can be imported by a second program: the others build one program from the client.
EXTRAS_LANGUAGES = ("python", "javascript", "typescript")


def configured_extras(config: Any) -> tuple[str, ...]:
    """The extras the settings turn on."""
    return tuple(name for name in EXTRAS if config.get(f"generate_{name}") is True)


OTHER_OPTION = "Other (type your answer)"

NON_INTERACTIVE_ASK_USER_MESSAGE = (
    "The user is running the CLI in non-interactive mode and cannot answer. "
    "Assume the best reasonable answer from context and continue. "
    "If you truly cannot proceed without a human choice, stop and instruct the caller "
    "to start a new session with a clearer, more specific prompt."
)

# Appended to every non-docs language's own codegen instructions, but only
# for the Claude Agent SDK backend (see ClaudeEngineer._get_codegen_
# instructions in claude/engineer.py, the only place this is actually appended —
# scoped there rather than in this shared BaseEngineer method specifically
# because the report_client_verified tool it references only exists for
# that one backend; OpenCode/Copilot/Cursor sessions would otherwise be
# told to call a tool that was never registered in their environment, a
# real regression flagged by automated review). Kept as one shared string
# here since the wording applies identically regardless of language, so it
# lives here once rather than being repeated in every partials/
# _language_*.md file. Replaces the old approach entirely: previously,
# --json-stream's real-time "client_executed" signal was inferred after
# the fact by pattern-matching the agent's own Bash tool calls
# (_is_client_verification_command, removed) — eight rounds of automated
# PR review kept finding new ways a generated shell command could *look*
# like a real execution without being one (quoted mentions, "||"/"&&"
# masking, control-flow bodies, quoted keywords, index-misaligned
# quoting from the fix for the previous one...). Suggested by the
# upstream maintainer directly on the PR: have the agent report
# verification itself via a dedicated tool call instead of inferring it
# from shell syntax after the fact — see claude/engineer.py's
# report_client_verified tool. This closes the whole bug class by
# construction rather than risking a ninth edge case.
REPORT_CLIENT_VERIFIED_INSTRUCTION = (
    "\n\nOnce you have confirmed the generated client actually works via a "
    "real live execution against the target, call the `report_client_verified` "
    "tool to report that. Call it only after a genuine successful "
    "run you have actually observed — never before, and never speculatively. "
    "If a run report was asked for, write it first: the tool reads it. When the tool "
    "answers that something is left to do, do it and call the tool again."
)


async def _read_line(prompt: str) -> str:
    """input() on a daemon thread: after a Ctrl-C at the prompt, asyncio.run() must not wait for Enter."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[str] = loop.create_future()

    def settle(outcome: tuple[Any, Any]) -> None:
        set_outcome, value = outcome
        if not future.done():
            set_outcome(value)

    def read() -> None:
        try:
            outcome: tuple[Any, Any] = (future.set_result, input(prompt))
        except BaseException as exc:  # noqa: BLE001  # EOF or Ctrl-C, handed back to the prompt
            outcome = (future.set_exception, exc)
        try:
            loop.call_soon_threadsafe(settle, outcome)
        except RuntimeError:
            pass  # the run already ended

    threading.Thread(target=read, name="rae-follow-up", daemon=True).start()
    return await future


class BaseEngineer(ABC):
    """Abstract base class for API reverse engineering implementations."""

    # Single source of truth lives in runs/clients.py's OUTPUT_LANGUAGE_EXTENSIONS so
    # script discovery and the run command dispatch stay in sync with codegen.
    _OUTPUT_LANGUAGE_EXTENSIONS = OUTPUT_LANGUAGE_EXTENSIONS

    # How the prompts tell the agent to ask the user something; an SDK without an ask tool words it its own way.
    ask_user = (
        "You have access to the AskUserQuestion tool to ask clarifying questions during your analysis when running "
        "interactively. Use it when you need to clarify requirements, prioritize features, or choose between "
        "approaches. It supports single-select, multi-select, and free-form questions. In non-interactive or "
        "scripted CLI runs, do not use AskUserQuestion — make reasonable assumptions from the HAR and prompt instead."
    )
    ask_user_agent_browser = (
        "For questions that truly need a human, use the **`AskUserQuestion`** tool "
        "(Reverse API Engineer renders that in the product UI)."
    )

    # The run's SDK session (a Claude, Copilot or OpenCode session, a Cursor agent), kept so /resume can
    # reopen it. With resume_session set the run reopens that session and starts from the user's next
    # message. cost_before is what the run spent earlier, for an SDK whose cost counts the whole session.
    sdk_session_id: str | None = None
    resume_session: str | None = None
    cost_before = 0.0
    on_session: Callable[[str], None] | None = None

    def _record_session(self, sid: Any) -> None:
        # A reopened session is already on the run, with its cost so far; recording it again would reset that.
        if isinstance(sid, str) and sid and sid not in (self.sdk_session_id, self.resume_session):
            self.sdk_session_id = sid
            if self.on_session is not None:
                self.on_session(sid)

    def _report_usage(self) -> None:
        """Gives the full-screen session the run's tokens and cost, for its spend chip and card."""
        from ..repl.ledger import LedgerUI

        if isinstance(self.ui, LedgerUI):
            self.ui.usage(self.usage_metadata)

    def _report_workspace(self) -> None:
        """Tells the full-screen session where the run's files are, for its verified step."""
        from ..repl.ledger import LedgerUI

        if isinstance(self.ui, LedgerUI):
            self.ui.workspace(self.scripts_dir, self.local_scripts_dir)

    def _client_verified(self) -> None:
        """The agent reported a client it ran live: the session's verified step and --json-stream's client_executed."""
        self._report_workspace()
        self._emit_json_event({"event": "client_executed", "script_path": str(self.scripts_dir / self._get_client_filename())})

    def _work_dir_note(self) -> str:
        return f"\n\n(Temporary files now go in `{self.work_dir}`, which exists and is deleted when this run ends.)"

    async def _opening_message(self, brief: str) -> str | None:
        """The first message of the run: its brief, or when resuming, the user's next message."""
        message = await self._prompt_follow_up() if self.resume_session else brief
        if message:
            self.message_store.save_prompt(message, opening=True)
            if self.resume_session:  # the conversation names the work folder of its earlier run, which is gone
                message += self._work_dir_note()
        return message

    def __init__(
        self,
        run_id: str,
        har_path: Path,
        prompt: str,
        model: str | None = None,
        additional_instructions: str | None = None,
        output_dir: str | None = None,
        verbose: bool = True,
        enable_sync: bool = False,
        sdk: str = "claude",
        is_fresh: bool = False,
        output_language: str = "python",
        output_mode: str = "client",
        interactive: bool = True,
        extras: tuple[str, ...] | list[str] = (),
    ) -> None:
        self.run_id = run_id
        self.har_path = har_path
        self.prompt = prompt
        self.model = model
        self.additional_instructions = additional_instructions
        self.output_mode = output_mode
        # What the run writes beside the client: a CLI, an MCP server. A docs run writes a spec only.
        self._wanted_extras = tuple(e for e in EXTRAS if e in extras) if output_mode != "docs" else ()

        # Select output directory based on mode
        if output_mode == "docs":
            self.scripts_dir = get_docs_dir(run_id, output_dir)
        else:
            self.scripts_dir = get_scripts_dir(run_id, output_dir)

        from ..repl.ledger import active

        bridge = active()
        self.ui: ClaudeUI | OpenCodeUI = bridge.ui() if bridge else ClaudeUI(verbose=verbose)  # type: ignore[assignment]
        self.usage_metadata: dict[str, Any] = {}
        self._tool_names: dict[str, str] = {}  # tool_use_id to tool name, to label results
        self.message_store = MessageStore(run_id, output_dir)
        self.enable_sync = enable_sync
        self.sdk = sdk
        self.is_fresh = is_fresh
        self.output_language = self._resolve_output_language(output_language)
        self.extras = self._wanted_extras if self.output_language in EXTRAS_LANGUAGES else ()
        self.existing_client_path = self._get_existing_client_path()
        self.sync_watcher: FileSyncWatcher | None = None
        self.local_scripts_dir: Path | None = None
        self._naming: threading.Thread | None = None
        self._sync_lock = threading.Lock()
        self._sync_closed = False
        self._stderr_error_shown = False
        # When False, _prompt_follow_up() returns None immediately so the
        # conversation loop in subclasses ends after the first generation.
        # Set this from --json / --no-interactive entry points.
        self.interactive = interactive
        self._json_event_sink: Any = None
        # Scratch space, removed when the run ends (runner.run_engine): named for this engine alone, as a run id can be
        # engineered twice at once.
        self.work_dir = (get_base_output_dir(output_dir) / f"tmp-{run_id}-{uuid.uuid4().hex[:8]}").absolute()

    # USD the run may spend before it is stopped, on an SDK that reports its cost as it goes (Sdk.caps_cost).
    max_cost: float | None = None
    budget_exceeded = False

    def _over_budget(self) -> bool:
        """Whether the run has spent its budget, from the cost reported so far."""
        if self.max_cost is not None and float(self.usage_metadata.get("estimated_cost_usd") or 0) >= self.max_cost:
            self.budget_exceeded = True
        return self.budget_exceeded

    def _budget_error(self) -> str:
        spent = float(self.usage_metadata.get("estimated_cost_usd") or 0)
        return f"stopped at the run's budget of ${self.max_cost:g} (spent ${spent:.2f})"

    @property
    def _report_path(self) -> Path | None:
        """Where the agent writes its report on the run, which only a program reads; None when it is not asked for one."""
        return self.work_dir / REPORT_FILENAME if self.output_mode == "client" and not self.interactive else None

    def _has_browser(self) -> bool:
        """Whether the agent can open the site itself; engineer mode only has the capture."""
        return False

    def _page_seen(self) -> bool:
        """Whether the agent can speak of the page as a browser shows it."""
        return True

    def _browser_summary(self) -> dict[str, Any] | None:
        """How the run's browser did; engineer mode has none."""
        return None

    def run_notes(self) -> RunNotes:
        """What the finished run says about itself, read before its work_dir goes."""
        report, warnings = read_report(self._report_path, self.scripts_dir, page_seen=self._page_seen()) if self._report_path else (None, [])
        browser = self._browser_summary()
        if browser and browser["error"]:
            browser["error"] = shown_error(browser["error"], self.scripts_dir)
        if browser and browser["status"] == "failed":
            warnings = [{"code": "browser_failed", "message": f"the browser never worked: {browser['error']}"}, *warnings]
        return RunNotes(report, browser, warnings)

    def _run_ended(self) -> None:
        """Lets go of what the run held, however it ended."""
        return None

    def _emit_json_event(self, event: dict[str, Any]) -> None:
        sink = self._json_event_sink
        if sink:
            sink(event)

    @staticmethod
    def _is_ask_user_tool_name(tool_name: str) -> bool:
        n = tool_name.lower().replace("-", "_")
        if n == "askuserquestion":
            return True
        return "ask" in n and "user" in n and "question" in n

    def _handle_cli_stderr(self, line: str) -> None:
        """Filter CLI subprocess stderr. Shows full output in DEBUG mode, otherwise shows a single clean error."""
        if DEBUG:
            self.ui.console.print(f"[dim]  stderr: {escape(line.rstrip())}[/dim]")
            return

        # Known noisy errors from the CLI control protocol — show once
        if "Error in hook callback" in line or "Stream closed" in line:
            if not self._stderr_error_shown:
                self._stderr_error_shown = True
                self.ui.console.print("  [dim]![/dim] [dim]cli stream error (set DEBUG=1 for details)[/dim]")
            return

        # Suppress other common noise (stack traces, source maps)
        if line.startswith("      at ") or "| " in line[:20]:
            return

    # Claude names the run's folder with Haiku, on the provider the run already uses; every other engine
    # slugifies its prompt, which goes nowhere else.
    names_folder_with_claude = False

    def _folder_name(self) -> str:
        """The name of the run's copy under ./scripts or ./docs."""
        if self.names_folder_with_claude and self.max_cost is None:  # the naming would be paid outside the budget
            name = generate_folder_name(self.prompt, sdk="claude", show_progress=False)
        else:
            name = _slugify(self.prompt)
        return safe_folder_name(name, self.run_id)

    def start_sync(self) -> None:
        """Start real-time file sync if enabled. The run starts while its folder is named and opened, and what it
        writes first is copied once the folder opens. A copy that cannot be made is reported; the run goes on."""
        if not self.enable_sync:
            return

        def name_then_open() -> None:
            try:
                name = self._folder_name()
                if self._sync_is_closed():
                    return
                watcher, local_dir = self._open_watcher(name)
                with self._sync_lock:
                    closed = self._sync_closed
                    if not closed:
                        self.sync_watcher, self.local_scripts_dir = watcher, local_dir
                if closed:
                    watcher.stop()  # the run ended while its folder opened
                else:
                    self.ui.sync_started(str(local_dir))
            except Exception as e:
                self._sync_failed(e)

        self._naming = threading.Thread(target=name_then_open, daemon=True)
        self._naming.start()

    def _sync_is_closed(self) -> bool:
        with self._sync_lock:
            return self._sync_closed

    def _local_root(self) -> Path:
        return Path.cwd() / ("docs" if self.output_mode == "docs" else "scripts")

    def _sync_failed(self, error: Exception) -> None:
        self.ui.sync_error(f"The run could not be copied to ./{self._local_root().name}: {error}")

    def _open_watcher(self, base_name: str) -> tuple[FileSyncWatcher, Path]:
        """A started watcher on a folder of the run's own, with what the agent already wrote copied into it."""
        local_dir = get_available_directory(self._local_root(), base_name)

        def on_sync(message: str) -> None:
            self.ui.sync_flash(message)

        def on_error(message: str) -> None:
            self.ui.sync_error(message)

        watcher = FileSyncWatcher(
            source_dir=self.scripts_dir,
            dest_dir=local_dir,
            on_sync=on_sync,
            on_error=on_error,
            debounce_ms=500,
        )
        watcher.start()
        try:
            watcher.flush()
        except BaseException:
            watcher.stop()
            raise
        return watcher, local_dir

    def stop_sync(self) -> None:
        """Stop real-time file sync, once the folder it copies to has its name."""
        if self._naming is not None:
            self._naming.join(timeout=FOLDER_NAME_WAIT + 15)
            self._naming = None
        with self._sync_lock:
            self._sync_closed = True  # a folder that opens later stops at once
            watcher, self.sync_watcher = self.sync_watcher, None
        if watcher:
            try:
                watcher.stop()
            except Exception as e:
                self.ui.sync_error(f"Failed to stop sync watcher: {e}")

    def flush_sync(self) -> None:
        """Flush pending sync events and ensure all files are synced locally. A folder still being named copies
        everything when it opens."""
        if self.sync_watcher:
            self.sync_watcher.flush()

    def get_sync_status(self) -> dict | None:
        """Get current sync status."""
        if self.sync_watcher:
            return self.sync_watcher.get_status()
        return None

    async def _ask_user_questions(self, questions: list[dict[str, Any]]) -> dict[str, str]:
        """Resolve AskUserQuestion prompts (interactive UI or non-interactive stub)."""
        if not self.interactive:
            answers: dict[str, str] = {}
            count = 0
            for q in questions:
                question_text = q.get("question", "") if isinstance(q, dict) else getattr(q, "question", "")
                if not question_text:
                    continue
                answers[question_text] = NON_INTERACTIVE_ASK_USER_MESSAGE
                count += 1
            if count:
                self.ui.console.print(
                    f"  [dim]AskUserQuestion skipped ({count} question(s); non-interactive mode)[/dim]"
                )
                self._emit_json_event({"event": "ask_user_skipped", "count": count})
            return answers
        return await self._ask_user_interactive(questions)

    async def _ask_user_interactive(self, questions: list[dict[str, Any]]) -> dict[str, str]:
        """Prompt the user interactively for answers to questions.

        Shared logic used by both ClaudeEngineer and CopilotEngineer.

        Args:
            questions: List of question dicts with keys: question, header, options, multiSelect

        Returns:
            Dict mapping question text to user's answer string.
        """
        from ..repl.ledger import active

        bridge = active()
        if bridge is not None:
            return await bridge.ask(questions)

        answers: dict[str, str] = {}

        self.ui.console.print()
        self.ui.console.print(f"  [{THEME_PRIMARY}]?[/{THEME_PRIMARY}] [bold white]Agent Question[/bold white]")
        self.ui.console.print()

        for q in questions:
            question_text = q.get("question", "") if isinstance(q, dict) else getattr(q, "question", "")
            header = q.get("header", "") if isinstance(q, dict) else getattr(q, "header", "")
            options = q.get("options", []) if isinstance(q, dict) else getattr(q, "options", [])
            multi_select = q.get("multiSelect", False) if isinstance(q, dict) else getattr(q, "multiSelect", False)

            if not question_text:
                continue

            if header:
                self.ui.console.print(f"  [dim]{escape(str(header))}[/dim]")

            try:
                if multi_select:
                    choices = self._option_choices(options)
                    if choices:
                        selected = await questionary.checkbox(
                            f" > {question_text}",
                            choices=choices,
                            qmark="",
                            style=questionary.Style(
                                [
                                    ("pointer", f"fg:{THEME_PRIMARY} bold"),
                                    ("highlighted", f"fg:{THEME_PRIMARY} bold"),
                                    ("selected", f"fg:{THEME_PRIMARY}"),
                                ]
                            ),
                        ).ask_async()

                        if selected is None:
                            raise KeyboardInterrupt

                        has_other = OTHER_OPTION in selected
                        labels = [self._get_opt_field(options[s], "label") for s in selected if s != OTHER_OPTION]

                        if has_other:
                            other_text = await questionary.text(
                                "   > Your answer: ",
                                qmark="",
                                style=questionary.Style([("question", f"fg:{THEME_SECONDARY}")]),
                            ).ask_async()
                            if other_text is None:
                                raise KeyboardInterrupt
                            if other_text.strip():
                                labels.append(other_text.strip())

                        answers[question_text] = ", ".join(labels)
                    else:
                        answer = await questionary.text(
                            f" > {question_text}",
                            qmark="",
                            style=questionary.Style([("question", f"fg:{THEME_SECONDARY}")]),
                        ).ask_async()
                        if answer is None:
                            raise KeyboardInterrupt
                        answers[question_text] = answer.strip()
                else:
                    choices = self._option_choices(options)
                    if choices:
                        answer = await questionary.select(
                            f" > {question_text}",
                            choices=choices,
                            qmark="",
                            style=questionary.Style(
                                [
                                    ("pointer", f"fg:{THEME_PRIMARY} bold"),
                                    ("highlighted", f"fg:{THEME_PRIMARY} bold"),
                                ]
                            ),
                        ).ask_async()

                        if answer is None:
                            raise KeyboardInterrupt

                        if answer == OTHER_OPTION:
                            answer = await questionary.text(
                                "   > Your answer: ",
                                qmark="",
                                style=questionary.Style([("question", f"fg:{THEME_SECONDARY}")]),
                            ).ask_async()
                            if answer is None:
                                raise KeyboardInterrupt
                            answers[question_text] = answer.strip()
                        else:
                            answers[question_text] = self._get_opt_field(options[answer], "label")
                    else:
                        answer = await questionary.text(
                            f" > {question_text}",
                            qmark="",
                            style=questionary.Style([("question", f"fg:{THEME_SECONDARY}")]),
                        ).ask_async()
                        if answer is None:
                            raise KeyboardInterrupt
                        answers[question_text] = answer.strip()

                self.ui.console.print(f"  [dim]→ {escape(str(answers[question_text]))}[/dim]")

            except KeyboardInterrupt:
                self.ui.console.print("  [dim]User cancelled question[/dim]")
                answers[question_text] = ""

        self.ui.console.print()
        return answers

    async def _prompt_follow_up(self) -> str | None:
        """Prompt user for a follow-up message. Returns None to finish.

        In non-interactive mode (e.g. --json / --no-interactive) returns None
        immediately so the conversation loop terminates after the first
        generation. Otherwise uses plain input() via executor instead of
        questionary to avoid terminal state issues after the SDK subprocess
        exits.
        """
        if not self.interactive:
            # Still flush sync so any partial output reaches disk before we exit.
            self.flush_sync()
            return None
        # Ensure all files are synced locally before waiting for user input
        self.flush_sync()
        from ..repl.ledger import active

        bridge = active()
        if bridge is not None:
            return await bridge.follow_up()
        self.ui.console.print()
        self.ui.console.print(f"  [{THEME_PRIMARY}]─[/{THEME_PRIMARY}] [dim]type a follow-up or press Enter to finish[/dim]")
        try:
            answer = await _read_line("  > ")
            if not answer or not answer.strip():
                return None
            return answer.strip()
        except (KeyboardInterrupt, EOFError, asyncio.CancelledError):
            # Ctrl-C at the prompt finishes the run, as Enter does: its last turn is complete.
            # (asyncio.run turns that Ctrl-C into a cancellation of this await.)
            return None

    @staticmethod
    def _get_opt_field(opt: Any, field: str) -> str:
        """Get a field from an option, supporting both dict and object access."""
        if isinstance(opt, dict):
            value = opt.get(field, "")
        else:
            value = getattr(opt, field, "")
        return "" if value is None else str(value)

    @classmethod
    def _option_choices(cls, options: list[Any]) -> list[questionary.Choice]:
        """Each option as "label - description", valued by its position since two can read alike, then Other. Empty
        without options."""
        choices = []
        for index, opt in enumerate(options):
            label, description = cls._get_opt_field(opt, "label"), cls._get_opt_field(opt, "description")
            choices.append(questionary.Choice(title=f"{label} - {description}" if description else label, value=index))
        return [*choices, questionary.Choice(title=OTHER_OPTION, value=OTHER_OPTION)] if choices else []

    def _get_output_extension(self) -> str:
        """Return file extension based on output language."""
        return self._OUTPUT_LANGUAGE_EXTENSIONS.get(self.output_language, ".py")

    def _get_existing_client_candidates(self) -> dict[str, Path]:
        """Return existing API client files keyed by language."""
        if self.output_mode == "docs":
            return {}

        candidates: dict[str, Path] = {}
        for language, extension in self._OUTPUT_LANGUAGE_EXTENSIONS.items():
            client_path = self.scripts_dir / f"api_client{extension}"
            if client_path.exists():
                candidates[language] = client_path
        return candidates

    def _get_recorded_client_path(self, existing_clients: dict[str, Path] | None = None) -> Path | None:
        """Return the last generated client path recorded in session history."""
        if self.output_mode == "docs" or self.is_fresh:
            return None

        try:
            session_manager = SessionManager(get_history_path())
            run_data = session_manager.get_run(self.run_id)
        except Exception:
            return None

        if not run_data:
            return None

        script_path = run_data.get("paths", {}).get("script_path")
        if not script_path:
            return None

        resolved_path = Path(script_path)
        if not resolved_path.exists():
            return None

        candidates = existing_clients or self._get_existing_client_candidates()
        if resolved_path not in candidates.values():
            return None

        return resolved_path

    def _get_preferred_existing_client(self) -> tuple[str, Path] | None:
        """Return the existing client that iterative edits should continue from."""
        if self.output_mode == "docs" or self.is_fresh:
            return None

        existing_clients = self._get_existing_client_candidates()
        if not existing_clients:
            return None

        recorded_client_path = self._get_recorded_client_path(existing_clients)
        if recorded_client_path:
            for language, client_path in existing_clients.items():
                if client_path == recorded_client_path:
                    return language, client_path

        return max(
            existing_clients.items(),
            key=lambda item: item[1].stat().st_mtime_ns,
        )

    def _resolve_output_language(self, requested_language: str) -> str:
        """Keep iterative edits in the same language as the existing client."""
        if self.output_mode == "docs" or self.is_fresh:
            return requested_language

        preferred_client = self._get_preferred_existing_client()
        if preferred_client:
            return preferred_client[0]

        return requested_language

    def _get_existing_client_path(self) -> Path | None:
        """Return the current client path when iterating on an existing run."""
        preferred_client = self._get_preferred_existing_client()
        return preferred_client[1] if preferred_client else None

    def _get_language_name(self) -> str:
        """Return a human-readable language name."""
        return {
            "python": "Python",
            "javascript": "JavaScript",
            "typescript": "TypeScript",
            "go": "Go",
            "java": "Java",
            "csharp": "C#",
            "php": "PHP",
            "ruby": "Ruby",
            "c": "C",
            "powershell": "PowerShell",
        }.get(self.output_language, "Python")

    def _get_existing_client_guidance(self) -> str:
        """Return prompt guidance for iterative edits on an existing client."""
        if self.output_mode == "docs" or self.is_fresh or not self.existing_client_path:
            return ""

        language_name = self._get_language_name()
        return (
            f"\nThere is already an existing {language_name} client for this run:\n"
            f"<existing_client>\n{self.existing_client_path}\n</existing_client>\n\n"
            f"**IMPORTANT: This is an iterative edit. Update that file in place and "
            f"keep the implementation in {language_name} unless the user explicitly asks "
            f"for a fresh rewrite.**\n"
        )

    def _get_client_filename(self) -> str:
        """Return the output filename based on mode."""
        if self.output_mode == "docs":
            return "openapi.json"
        return f"api_client{self._get_output_extension()}"

    @staticmethod
    def _quote_path(path: str | Path) -> str:
        """Shell-quote a path for the platform's default shell.

        shlex.quote is POSIX-only: cmd.exe/PowerShell pass its single quotes
        through literally, so a spaced Windows path would break apart.
        list2cmdline applies the double-quoting rules cmd.exe/CreateProcess
        parse. Known boundary: PowerShell still expands `$` and backtick
        inside double quotes, and no quoting satisfies cmd.exe and PowerShell
        simultaneously for such paths — cmd-safe is the chosen baseline, and
        paths whose components contain `$`/backtick are not supported on
        Windows.
        """
        if sys.platform == "win32":
            return subprocess.list2cmdline([str(path)])
        return shlex.quote(str(path))

    def _get_run_command(self) -> str:
        """Return the command to run the generated client."""
        if self.output_language == "java":
            # Unlike python/node/npx (which happily take a plain relative
            # filename regardless of the agent's actual cwd, scripts_dir.
            # parent.parent — see analyze_and_generate's ClaudeAgentOptions),
            # Maven hard-fails immediately if invoked from a directory with
            # no pom.xml, no upward search. -f points it straight at the
            # right project file regardless of cwd, rather than relying on
            # the agent to cd there itself first. shlex.quote(), not manual
            # double-quoting — output_dir (and so scripts_dir) isn't
            # guaranteed free of shell metacharacters, and naive f'"{path}"'
            # still lets $()/backticks expand inside double quotes.
            # .resolve(): a relative --output-dir would otherwise be
            # re-interpreted against the agent's cwd (scripts_dir.parent.
            # parent) instead of the original cwd it was relative to,
            # pointing -f at the wrong, doubly-nested location.
            # exec:exec (spawn a real java process), not exec:java —
            # exec:java invokes main() reflectively in-process, which fails
            # on the package-private ApiClient class the Java partial
            # requires ("symbolic reference class is not accessible").
            pom = self._quote_path(str(self.scripts_dir.resolve() / "pom.xml"))
            return f"mvn -q -f {pom} compile exec:exec"
        if self.output_language == "csharp":
            # Unlike python/node/npx (which happily take a plain relative
            # filename regardless of the agent's actual cwd, scripts_dir.
            # parent.parent — see analyze_and_generate's ClaudeAgentOptions),
            # a bare `dotnet run` only looks for a project file in the
            # current directory. --project points it straight at this run's
            # own .csproj regardless of cwd, rather than relying on the
            # agent to cd there itself first. shlex.quote(), not manual
            # double-quoting — output_dir (and so scripts_dir) isn't
            # guaranteed free of shell metacharacters, and naive f'"{path}"'
            # still lets $()/backticks expand inside double quotes.
            # .resolve(): a relative --output-dir would otherwise be
            # re-interpreted against the agent's cwd (scripts_dir.parent.
            # parent) instead of the original cwd it was relative to,
            # pointing --project at the wrong, doubly-nested location.
            csproj = self._quote_path(str(self.scripts_dir.resolve() / "ApiClient.csproj"))
            return f"dotnet run --project {csproj}"
        if self.output_language == "php":
            # Full path, not a bare relative "php api_client.php": the
            # agent's cwd for the whole session is scripts_dir.parent.parent
            # (see analyze_and_generate's ClaudeAgentOptions), not
            # scripts_dir itself where the script is actually saved. python/
            # node/npx get away with a bare relative filename here since
            # this is already how they're shipped and evidently work in
            # practice, but there's no reason to leave a new language
            # exposed to the same ambiguity when it's this cheap to remove.
            # shlex.quote(), not manual double-quoting — output_dir (and so
            # scripts_dir) isn't guaranteed free of shell metacharacters,
            # and naive f'"{path}"' still lets $()/backticks expand inside
            # double quotes (confirmed live: shlex.quote handles this, plain
            # double-quoting doesn't).
            # .resolve(): a relative --output-dir would otherwise be
            # re-interpreted against the agent's cwd (scripts_dir.parent.
            # parent) instead of the original cwd it was relative to,
            # pointing this command at the wrong, doubly-nested location.
            path = self._quote_path(str(self.scripts_dir.resolve() / self._get_client_filename()))
            return f"php {path}"
        if self.output_language == "ruby":
            # Full path, not a bare relative "ruby api_client.rb": the
            # agent's cwd for the whole session is scripts_dir.parent.parent
            # (see analyze_and_generate's ClaudeAgentOptions), not
            # scripts_dir itself where the script is actually saved — the
            # same working-directory ambiguity fixed for Go/Java/C#/PHP.
            # shlex.quote (not manual double-quoting) so shell metacharacters
            # in the path can't be interpreted as command substitution.
            # .resolve(): a relative --output-dir would otherwise be
            # re-interpreted against the agent's cwd (scripts_dir.parent.
            # parent) instead of the original cwd it was relative to,
            # pointing this command at the wrong, doubly-nested location.
            path = self._quote_path(str(self.scripts_dir.resolve() / self._get_client_filename()))
            return f"ruby {path}"
        if self.output_language == "c":
            # Unlike every other language here, C needs an explicit compile
            # step before it can run at all — one shell command chains
            # both. Full paths throughout, not bare relative filenames: the
            # agent's cwd for the whole session is scripts_dir.parent.parent
            # (see analyze_and_generate's ClaudeAgentOptions), not
            # scripts_dir where the source/output actually live.
            # shlex.quote (not manual double-quoting) so shell metacharacters
            # in any of these three paths can't be interpreted as command
            # substitution. .resolve(): a relative --output-dir would
            # otherwise be re-interpreted against the agent's cwd (scripts_
            # dir.parent.parent) instead of the original cwd it was relative
            # to, pointing all three at the wrong, doubly-nested location.
            resolved = self.scripts_dir.resolve()
            source = self._quote_path(str(resolved / self._get_client_filename()))
            cjson = self._quote_path(str(resolved / "cJSON.c"))
            binary = self._quote_path(str(resolved / "api_client"))
            return f"cc {source} {cjson} -lcurl -o {binary} && {binary}"
        if self.output_language == "powershell":
            # Unlike python/node/npx (which happily take a plain relative
            # filename regardless of the agent's actual cwd, scripts_dir.
            # parent.parent — see analyze_and_generate's ClaudeAgentOptions),
            # the module itself (api_client.psm1) isn't runnable — the
            # command targets the fixed companion Example.ps1, which Imports
            # the module and calls its exported functions, the same
            # project-file indirection used for Java's pom.xml and C#'s
            # csproj. shlex.quote()-equivalent via _quote_path(), not manual
            # double-quoting — output_dir (and so scripts_dir) isn't
            # guaranteed free of shell metacharacters, and naive f'"{path}"'
            # still lets $()/backticks expand inside double quotes.
            # .resolve(): a relative --output-dir would otherwise be
            # re-interpreted against the agent's cwd (scripts_dir.parent.
            # parent) instead of the original cwd it was relative to,
            # pointing -File at the wrong, doubly-nested location.
            example = self._quote_path(str(self.scripts_dir.resolve() / "Example.ps1"))
            return f"pwsh -NoProfile -File {example}"
        return {
            "python": "python api_client.py",
            "javascript": "node api_client.js",
            "typescript": "npx tsx api_client.ts",
            "go": "go run api_client.go",
        }.get(self.output_language, "python api_client.py")

    def _get_codegen_instructions(self) -> str:
        """Return codegen instructions from the appropriate template partial.

        Base version, shared by every SDK backend (OpenCode, Copilot,
        Cursor, Claude) — deliberately does NOT append
        REPORT_CLIENT_VERIFIED_INSTRUCTION here. That tool only exists for
        the Claude Agent SDK path (see claude/engineer.py's
        _build_verification_mcp_server); telling every other backend's
        agent to call it too would just be an instruction for a tool that
        was never registered in its environment. See ClaudeEngineer's own
        override, the one place this actually applies.
        """
        from ..prompts import load

        work_dir = load("partials/_work_dir", work_dir=str(self.work_dir))
        if self.output_mode == "docs":
            return load("partials/_docs_instructions", scripts_dir=str(self.scripts_dir)) + work_dir

        instructions = load(
            f"partials/_language_{self.output_language}",
            scripts_dir=str(self.scripts_dir),
            client_filename=self._get_client_filename(),
            run_command=self._get_run_command(),
        )
        extension = Path(self._get_client_filename()).suffix
        for extra in self.extras:
            instructions += load(f"partials/_extra_{extra}", scripts_dir=str(self.scripts_dir), extension=extension)
        instructions += load("partials/_check_values") + work_dir
        if self._report_path:
            instructions += load("partials/_report", report_path=str(self._report_path))
        return instructions

    def _build_prompts(self) -> tuple[str, str]:
        """Build the (system_prompt, user_message) pair for analysis.

        Returns:
            Tuple of (system_prompt_text, user_message_text).
        """
        from ..prompts import load

        is_docs = self.output_mode == "docs"
        language_name = self._get_language_name()

        if is_docs:
            mode_description = "generate an OpenAPI 3.0 specification documenting"
            task_description = "OpenAPI documentation"
        else:
            mode_description = (
                f"reverse engineer API calls and generate production-ready "
                f"{language_name} code that replicates"
            )
            task_description = f"{language_name} API client"

        attempt_log_section = (
            ""
            if is_docs
            else (
                "If your first attempt doesn't work, analyze what went wrong and try again. "
                "Document each attempt and what you learned.\n\n"
                "<attempt_log>\n"
                "For each attempt (up to 5), document:\n"
                "- Attempt number\n"
                "- What approach you tried\n"
                "- What error or issue occurred (if any)\n"
                "- What you changed for the next attempt\n"
                "</attempt_log>\n\n"
            )
        )

        scratchpad_extra = (
            ""
            if is_docs
            else "- Decide whether `requests` will be sufficient or if Playwright is needed"
        )

        system_prompt = load(
            "engineer/system",
            ask_user=self.ask_user,
            mode_description=mode_description,
            task_description=task_description,
            codegen_instructions=self._get_codegen_instructions(),
            scratchpad_extra=scratchpad_extra,
            attempt_log_section=attempt_log_section,
            after_verb="documenting" if is_docs else "testing",
            quality_check=(
                "The completeness and accuracy of the OpenAPI spec"
                if is_docs
                else "Whether the implementation works"
            ),
            output_type="spec" if is_docs else "code",
        )

        additional_instructions = (
            f"\n\nAdditional instructions:\n{self.additional_instructions}"
            if self.additional_instructions
            else ""
        )

        user_message = load(
            "engineer/user",
            har_path=str(self.har_path),
            prompt=self.prompt,
            scripts_dir=str(self.scripts_dir),
            existing_client_guidance=self._get_existing_client_guidance(),
            additional_instructions=additional_instructions,
            tag_mode_label="Documentation" if is_docs else "Re-engineer",
            run_id=self.run_id,
            har_parent=str(self.har_path.parent),
            existing_label="docs" if is_docs else "scripts",
            messages_path=str(self.message_store.messages_path.parent),
            is_fresh=str(self.is_fresh).lower(),
            existing_artifact="documentation" if is_docs else "script",
        )

        return system_prompt, user_message

    # What a run does: "engineer" works from a saved capture; "agent" drives a browser first (agent.py).
    mode = "engineer"

    def _browser_ready(self) -> bool:
        """Engineer mode drives no browser."""
        return True

    def _first_message(self, system_prompt: str, opening: str) -> str:
        """What SDKs without a separate system prompt send first; a reopened session already holds the brief."""
        return opening if self.resume_session else f"{system_prompt}\n\n{opening}"

    def _run_prompts(self) -> tuple[str, str]:
        """(system prompt, opening brief) of the run."""
        return self._build_prompts()

    def _browser_servers(self) -> dict[str, Any]:
        """Browser MCP servers for the session, in the SDK's own format; engineer mode works from the HAR."""
        return {}

    def _failure_hint(self, message: str) -> None:
        """What to try after a failed run, printed under its error; engines without advice print nothing."""
        return None

    @abstractmethod
    async def analyze_and_generate(self) -> dict[str, Any] | None:
        """Runs the conversation: the opening brief, then follow-ups until the user is done.

        A stop (Ctrl-C, or the task cancelled) is raised again with ``partial_result``, the last
        finished turn's result, for ``runner.run_engine`` to keep.
        """
