"""Abstract base class for API reverse engineering."""

import asyncio
import os
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rich.markup import escape

from ..checks.report import REPORT_FILENAME, RunNotes, read_report, shown_error
from ..paths import get_base_output_dir, get_docs_dir, get_scripts_dir
from ..runs.clients import OUTPUT_LANGUAGE_EXTENSIONS
from ..ui.opencode import OpenCodeUI
from ..ui.terminal import THEME_PRIMARY, ClaudeUI
from .existing import ExistingClient
from .hiding import HidesCredentials, mark_session, reopened_note
from .messages import MessageStore
from .questions import Questions, read_line
from .running import RunCommand
from .syncing import ClientSync

DEBUG = os.environ.get("DEBUG", "0") == "1"

# What a run can write beside its client, each named by its setting generate_<name>.
EXTRAS = ("cli", "mcp")
# The languages whose client can be imported by a second program: the others build one program from the client.
EXTRAS_LANGUAGES = ("python", "javascript", "typescript")


def configured_extras(config: Any) -> tuple[str, ...]:
    """The extras the settings turn on."""
    return tuple(name for name in EXTRAS if config.get(f"generate_{name}") is True)


NON_INTERACTIVE_ASK_USER_MESSAGE = (
    "The user is running the CLI in non-interactive mode and cannot answer. "
    "Assume the best reasonable answer from context and continue. "
    "If you truly cannot proceed without a human choice, stop and instruct the caller "
    "to start a new session with a clearer, more specific prompt."
)

# For the backends that have the report_client_verified tool: whether the client works is told by the agent, since a shell
# command cannot say reliably that it ran the client.
REPORT_CLIENT_VERIFIED_INSTRUCTION = (
    "\n\nOnce you have confirmed the generated client actually works via a "
    "real live execution against the target, call the `report_client_verified` "
    "tool to report that. Call it only after a genuine successful "
    "run you have actually observed — never before, and never speculatively. "
    "If a run report was asked for, write it first: the tool reads it. When the tool "
    "answers that something is left to do, do it and call the tool again."
)


class BaseEngineer(HidesCredentials, ABC):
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
                if self.privacy and not self.credentials_in_earlier_turns:  # an SDK can reopen a session under a new id
                    mark_session(self, hidden=True)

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
        note = f"\n\n(Temporary files now go in `{self.work_dir}`, which exists and is deleted when this run ends.)"
        return note + reopened_note(self)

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
        self.questions = Questions(self)
        self.existing = ExistingClient(self)
        self.running = RunCommand(self)
        self.sync = ClientSync(self)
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
        self.output_language = self.existing.output_language(output_language)
        self.extras = self._wanted_extras if self.output_language in EXTRAS_LANGUAGES else ()
        self.existing_client_path = self.existing.path()
        self.local_scripts_dir: Path | None = None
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

    # Whether its commands and files are held in a sandbox, on an SDK that has one (Sdk.sandboxes).
    sandboxed = False

    def _start_url(self) -> str | None:
        """The address the run starts at, which its sandbox always lets it reach."""
        return None

    def _capture_dirs(self) -> list[Path]:
        """What the run recorded, which its sandbox lets it read."""
        return [] if self.privacy else [self.har_path.parent]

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

    def _seen_in_own_chrome(self) -> bool:
        """Whether the agent opened the site in the user's own Chrome."""
        return False

    def _browser_summary(self) -> dict[str, Any] | None:
        """How the run's browser did; engineer mode has none."""
        return None

    def run_notes(self) -> RunNotes:
        """What the finished run says about itself, read before its work_dir goes."""
        report: dict[str, Any] | None = None
        warnings: list[dict[str, str]] = []
        if self._report_path:
            report, warnings = read_report(
                self._report_path, self.scripts_dir, page_seen=self._page_seen(), own_chrome=self._seen_in_own_chrome()
            )
        browser = self._browser_summary()
        if browser and browser["error"]:
            browser["error"] = shown_error(browser["error"], self.scripts_dir)
        if browser and browser["status"] == "failed":
            warnings = [{"code": "browser_failed", "message": f"the browser never worked: {browser['error']}"}, *warnings]
        return RunNotes(report, browser, [*warnings, *self._privacy_warnings()])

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
        return await self.questions.ask(questions)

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
            self.sync.flush()
            return None
        # Ensure all files are synced locally before waiting for user input
        self.sync.flush()
        from ..repl.ledger import active

        bridge = active()
        if bridge is not None:
            return await bridge.follow_up()
        self.ui.console.print()
        self.ui.console.print(f"  [{THEME_PRIMARY}]─[/{THEME_PRIMARY}] [dim]type a follow-up or press Enter to finish[/dim]")
        try:
            answer = await read_line("  > ")
            if not answer or not answer.strip():
                return None
            return answer.strip()
        except (KeyboardInterrupt, EOFError, asyncio.CancelledError):
            # Ctrl-C at the prompt finishes the run, as Enter does: its last turn is complete.
            # (asyncio.run turns that Ctrl-C into a cancellation of this await.)
            return None

    def _get_output_extension(self) -> str:
        """Return file extension based on output language."""
        return self._OUTPUT_LANGUAGE_EXTENSIONS.get(self.output_language, ".py")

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

    def _get_client_filename(self) -> str:
        """Return the output filename based on mode."""
        if self.output_mode == "docs":
            return "openapi.json"
        return f"api_client{self._get_output_extension()}"

    def _get_codegen_instructions(self) -> str:
        """What to write and how to run it, for the run's language or for docs. Common to every engine."""
        from ..prompts import load

        work_dir = load("partials/_work_dir", work_dir=str(self.work_dir))
        if self.sandboxed:
            work_dir += load("partials/_sandbox", scripts_dir=str(self.scripts_dir), work_dir=str(self.work_dir))
        if self.privacy:
            work_dir += load("partials/_hidden_credentials", scripts_dir=str(self.scripts_dir))
        if self.output_mode == "docs":
            return load("partials/_docs_instructions", scripts_dir=str(self.scripts_dir)) + work_dir

        instructions = load(
            f"partials/_language_{self.output_language}",
            scripts_dir=str(self.scripts_dir),
            client_filename=self._get_client_filename(),
            run_command=self.running.command(),
        )
        instructions += load("partials/_result", run_command=self.running.command())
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
            har_path=str(self._shown_har),
            prompt=self.prompt,
            scripts_dir=str(self.scripts_dir),
            existing_client_guidance=self.existing.guidance(),
            additional_instructions=additional_instructions,
            tag_mode_label="Documentation" if is_docs else "Re-engineer",
            run_id=self.run_id,
            har_parent=str(self._shown_har.parent),
            existing_label="docs" if is_docs else "scripts",
            messages_path=str(self._shown_logs()),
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
