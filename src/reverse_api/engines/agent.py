"""Agent mode on any SDK: the agent drives a browser, then writes the client from what it captured.

Providers ``auto`` and ``chrome-mcp`` give the agent a browser MCP server. With ``agent-browser``
the agent shells the Vercel ``agent-browser`` CLI instead, installed before the run when missing.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from ..browser.agentbrowser import agent_browser_prompt_fields, ensure_agent_browser_runtime, print_agent_browser_setup_notices
from ..browser.chrome import CHROME_DEVTOOLS_MCP_PACKAGE, chrome_connect_args, user_chrome_socket
from ..browser.profile import SavedProfile
from ..browser.relay import Relay
from ..browser.working_tab import LABEL
from ..checks.report import BrowserLog
from ..config import playwright_mcp_args
from ..paths import get_har_dir
from ..system import node
from .base import BaseEngineer

PROVIDERS = ("auto", "chrome-mcp", "agent-browser")


@dataclass(frozen=True)
class BrowserServer:
    """The browser MCP server of a run: the npm package ``package``, started with ``args``."""

    name: str
    package: str
    args: list[str]
    shield: Callable[[list[str]], list[str]] | None = None
    """Puts rae between the server and the agent, to hide the credentials."""
    args_here: Callable[[], list[str]] | None = None
    """The arguments instead of ``args`` when it starts on this machine."""

    def command(self, *, here: bool = True) -> list[str]:
        """rae's own copy of the package, or npx for a server that starts it on another machine."""
        if here:
            command = node.node_command(self.package, self.args_here() if self.args_here else self.args)
            return self.shield(command) if self.shield else command
        return node.npx_command(self.package, self.args)

    def stdio(self) -> dict[str, Any]:
        command = self.command()
        return {"type": "stdio", "command": command[0], "args": command[1:]}


class AgentMode(BaseEngineer):
    """What an SDK's engineer adds in agent mode; each SDK's agent engineer lists it before that engineer."""

    mode = "agent"

    def __init__(
        self,
        run_id: str,
        prompt: str,
        *,
        output_dir: str | None = None,
        agent_provider: str = "auto",
        headless: bool = False,
        start_url: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            run_id=run_id,
            har_path=get_har_dir(run_id, output_dir) / "recording.har",
            prompt=prompt,
            output_dir=output_dir,
            **kwargs,
        )
        # Names the Playwright capture and the agent-browser session. the cli renames it on resume,
        # so the new capture does not replace the run's first one.
        self.mcp_run_id = run_id
        self.agent_provider = agent_provider if agent_provider in PROVIDERS else "auto"  # an old setting starts Playwright too
        # MCP providers launch their browser headless; agent-browser only words its prompt for it.
        self.headless = headless
        self.start_url = start_url
        self._profile = SavedProfile()
        self._relay: Relay | None = None
        self._browser_log = BrowserLog()
        self.message_store.on_tool_result = self._browser_log.record

    def _start_url(self) -> str | None:
        return self.start_url

    def _capture_dirs(self) -> list[Path]:
        return [] if self.privacy else [self.har_path.parent, self.har_path.parent.parent / self.mcp_run_id]

    def _has_browser(self) -> bool:
        return True

    def _page_seen(self) -> bool:
        return self.agent_provider == "agent-browser" or self._browser_log.page_read  # agent-browser runs from the shell, unseen

    def _seen_in_own_chrome(self) -> bool:
        return self.agent_provider == "chrome-mcp" and not self.headless and (self._browser_log.page_read or self._browser_log.page_opened)

    def _credentials_shown_by(self) -> str | None:
        return "agent-browser, which the agent runs from its own shell" if self.agent_provider == "agent-browser" else super()._credentials_shown_by()

    def _browser_summary(self) -> dict[str, Any] | None:
        return None if self.agent_provider == "agent-browser" else self._browser_log.summary()

    def _run_ended(self) -> None:
        self._profile.release()
        relay, self._relay = self._relay, None
        if relay:
            relay.stop()
        super()._run_ended()

    def _browser_server(self) -> BrowserServer | None:
        """None with agent-browser, which the agent runs from the shell."""
        if self.agent_provider == "agent-browser":
            return None
        if self.agent_provider == "chrome-mcp":
            # A trace would send the pages' addresses to Google.
            chrome_args = ["--no-usage-statistics", *(["--no-performance-crux"] if self.privacy else [])]
            connect = chrome_connect_args(self.headless)
            here = None if self.headless else lambda: [*chrome_args, *(self._through_relay() or connect)]
            shield = self._shield(None, own_temporary=True)
            return BrowserServer("chrome-devtools", CHROME_DEVTOOLS_MCP_PACKAGE, [*chrome_args, *connect], shield, here)
        fresh_profile = self.sandboxed or not self._profile.claim()  # the saved one holds the user's sign-ins
        package, *args = playwright_mcp_args(self.mcp_run_id, self.har_path, headless=self.headless, isolated=fresh_profile)
        if self.sandboxed or self.privacy:  # its page copies and logs would go in the client's folder
            args += ["--output-dir", str(self.work_dir / "browser")]
        labelled = None if self.headless else lambda: [*args, "--init-script", str(LABEL)]
        return BrowserServer("playwright", package, args, self._shield(self.har_path.parent.parent / self.mcp_run_id), labelled)

    def _through_relay(self) -> list[str]:
        """The arguments that lead to the user's Chrome through rae's relay; none when it cannot start."""
        self._relay = self._relay or Relay(user_chrome_socket)
        folder = self._relay.start()
        return ["--autoConnect", "--userDataDir", str(folder)] if folder else []

    def _shield(self, recording: Path | None, *, own_temporary: bool = False) -> Callable[[list[str]], list[str]] | None:
        """``own_temporary`` not for Playwright: its sockets go in the temporary folder, whose path must be short."""
        return partial(self.privacy.shield, recording=recording, own_temporary=own_temporary) if self.privacy else None

    def _browser_ready(self) -> bool:
        """Sets agent-browser up when the run uses it; reports why it cannot run."""
        if self.agent_provider != "agent-browser":
            return True
        setup = ensure_agent_browser_runtime()
        print_agent_browser_setup_notices(self.ui.console, setup)
        if setup.ok:
            return True
        error = setup.error or "agent-browser setup failed"
        self.ui.error(error)
        self.message_store.save_error(error)
        return False

    def _run_prompts(self) -> tuple[str, str]:
        return self._build_auto_prompts()

    async def _opening_message(self, brief: str) -> str | None:
        """A resumed agent-browser run gets a new session and HAR: the brief that named them is not sent again."""
        message = await super()._opening_message(brief)
        if not message or not self.resume_session or self.agent_provider != "agent-browser" or self.mcp_run_id == self.run_id:
            return message
        from ..prompts import load

        session = agent_browser_prompt_fields(run_id=self.mcp_run_id, headless=self.headless)["agent_browser_session"]
        har_path = self.har_path.parent.parent / self.mcp_run_id / "recording.har"
        return load("auto/agent_browser_resume", agent_browser_session=session, har_path=str(har_path)) + message

    def _build_auto_prompts(self) -> tuple[str, str]:
        """(system prompt, user message): the role and output format, then the mission and browser workflow."""
        from ..prompts import load

        if self.agent_provider == "chrome-mcp":
            browser_tool_label, template = "Chrome DevTools MCP", "auto/user_chrome_mcp"
        elif self.agent_provider == "agent-browser":
            browser_tool_label, template = "Vercel agent-browser (shell CLI)", "auto/user_agent_browser"
        else:
            browser_tool_label, template = "MCP", "auto/user_playwright"

        language_name = self._get_language_name()
        system_prompt = load(
            "auto/system",
            browser_tool_label=browser_tool_label,
            language_name=language_name,
            codegen_instructions=self._get_codegen_instructions(),
            output_files=self._get_auto_output_files(language_name, self._get_client_filename()),
        )

        fields: dict[str, Any] = {
            "prompt": self.prompt,
            "scripts_dir": str(self.scripts_dir),
            "start_url_block": "\n" + load("auto/start_url", start_url=self.start_url) if self.start_url else "",
        }
        if self.agent_provider == "chrome-mcp":
            kind = "headless" if self.headless else "own"
            fields.update(browser_kind=load(f"partials/_browser_{kind}"), no_connection=load(f"partials/_no_connection_{kind}"))
        else:
            fields["har_path"] = str(self._shown_har)
        if self.agent_provider == "agent-browser":
            fields.update(
                agent_browser_prompt_fields(run_id=self.mcp_run_id, headless=self.headless),
                ask_user_agent_browser=self.ask_user_agent_browser,
            )
        user_message = load(template, **fields)
        return system_prompt, user_message

    def _get_auto_output_files(self, language_name: str, client_filename: str) -> str:
        """The files the agent is asked to write, for the system prompt."""
        base = (
            f"1. `{self.scripts_dir}/{client_filename}` - Production {language_name} API client\n"
            f"2. `{self.scripts_dir}/README.md` - Documentation with usage examples"
        )
        if self.output_language == "javascript":
            return base + f"\n3. `{self.scripts_dir}/package.json` - Only if external dependencies are needed"
        elif self.output_language == "typescript":
            return base + f"\n3. `{self.scripts_dir}/package.json` - Dependencies and run scripts"
        elif self.output_language == "go":
            return base + (
                f"\n3. `{self.scripts_dir}/go.mod` and `{self.scripts_dir}/go.sum` - "
                "Only if external dependencies are needed"
            )
        elif self.output_language == "java":
            return base + f"\n3. `{self.scripts_dir}/pom.xml` - Maven project file (Gson dependency, exec-maven-plugin)"
        elif self.output_language == "csharp":
            return base + f"\n3. `{self.scripts_dir}/ApiClient.csproj` - .NET project file"
        elif self.output_language == "c":
            return base + (
                f"\n3. `{self.scripts_dir}/cJSON.c` and `{self.scripts_dir}/cJSON.h` - "
                "Vendored JSON library"
            )
        elif self.output_language == "powershell":
            return base + f"\n3. `{self.scripts_dir}/Example.ps1` - Imports the module and demonstrates usage"
        return base
