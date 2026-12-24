"""OpenCode-specific Terminal UI with live streaming updates."""

import json
from typing import Any

from rich.console import Console
from rich.errors import MarkupError
from rich.live import Live
from rich.markup import escape
from rich.text import Text

from .terminal import ERROR_CTA, LiveHooks, print_session_header
from .theme import THEME_DIM, THEME_PRIMARY


class OpenCodeUI(LiveHooks):
    """Terminal UI for OpenCode with live streaming support."""

    def __init__(self, console: Console | None = None, verbose: bool = True) -> None:
        self.console = console or Console()
        self.verbose = verbose
        self._live: Live | None = None
        self._current_text = ""
        self._current_tool: str | None = None
        self._tool_status: str = ""
        self._session_status: str = "idle"
        self._tools_used: list[str] = []

    def header(
        self,
        run_id: str,
        prompt: str,
        model: str | None = None,
        sdk: str | None = None,
        mode: str | None = None,
    ) -> None:
        """Display the session header."""
        print_session_header(self.console, run_id, prompt, model=model, sdk=sdk, mode=mode)

    def start_analysis(self) -> None:
        """Display analysis start message."""
        self.console.print(" [dim]decoding starting...[/dim]")
        self.console.print()

    def health_check(self, health: dict[str, Any]) -> None:
        """Display server health status."""
        version = health.get("version", "unknown")
        self.console.print(f"  [dim]server: OpenCode v{version}[/dim]")

    def server_started(self, package: str, base_url: str) -> None:
        """Display managed server startup."""
        self.console.print(f"  [dim]started: {package} at {base_url}[/dim]")

    def compatibility_warning(self, message: str) -> None:
        """Display a concise warning for an older or unknown server version."""
        self.console.print(f"  [yellow]warning:[/yellow] {message}")

    def ollama_ready(self, model: str, started: bool = False) -> None:
        """Display the validated Ollama model and daemon state."""
        action = "started" if started else "connected"
        self.console.print(f"  [dim]ollama: {action}, using {model}[/dim]")

    def session_created(self, session_id: str) -> None:
        """Display session creation."""
        self.console.print(f"  [dim]session: {session_id[:16]}...[/dim]")

    def model_info(self, provider: str, model: str) -> None:
        """Display the actual provider and model being used."""
        self.console.print(f"  [dim]using: {provider}/{model}[/dim]")

    def start_streaming(self) -> None:
        """Start the live display for streaming updates."""
        self._live = Live(
            self._build_display(),
            console=self.console,
            refresh_per_second=10,
            transient=True,
        )
        self._live.start()

    def stop_streaming(self) -> None:
        """Stop the live display."""
        if self._live:
            self._live.stop()
            self._live = None

    def _build_display(self) -> Text:
        """Build the current display state."""
        display = Text()

        # Show current text (LLM output/thinking) - last few lines
        if self._current_text:
            # Show last portion of text to keep display manageable
            lines = self._current_text.strip().split("\n")
            # Show last 8 lines
            display_lines = lines[-8:] if len(lines) > 8 else lines
            for line in display_lines:
                # Truncate long lines
                if len(line) > 100:
                    line = line[:97] + "..."
                display.append(f"  {line}\n", style=THEME_DIM)

        # Show current tool if running
        if self._current_tool and self._tool_status == "running":
            display.append("  ⟳ ", style=THEME_PRIMARY)
            display.append(f"{self._current_tool}", style="white")
            display.append(" running...\n", style=THEME_DIM)

        return display

    def update_text(self, text: str, delta: str | None = None, part_id: str | None = None) -> None:
        """Update the streaming text display."""
        _ = part_id
        if delta:
            self._current_text += delta
        else:
            self._current_text = text

        if self._live:
            self._live.update(self._build_display())

    def tool_start(self, tool_name: str, tool_input: dict | None = None, call_id: str | None = None) -> None:
        """Display when a tool starts execution."""
        _ = call_id  # accepted for parity with the other UIs; not rendered
        self._current_tool = tool_name
        self._tool_status = "running"
        self._tools_used.append(tool_name)

        args = tool_input if isinstance(tool_input, dict) else {}
        tl = (tool_name or "").lower()
        icon = "◇" if tl.startswith("mcp") else ">"
        header = tool_name or "tool"
        if tl.startswith("mcp_"):
            rest = tool_name[4:].replace("__", " · ").replace("_", " ")
            header = rest[:56] + ("…" if len(rest) > 56 else "")
        elif len(header) > 48:
            header = header[:45] + "…"

        input_summary = self._summarize_input(tool_name, args)
        self.console.print(f"  [dim]{icon}[/dim] [white]{escape(header)}[/white]")
        if input_summary:
            self.console.print(f"      {input_summary}")

        if self._live:
            self._live.update(self._build_display())

    def tool_result(self, tool_name: str, is_error: bool = False, output: str | None = None, call_id: str | None = None) -> None:
        """Display when a tool completes."""
        _ = call_id
        self._current_tool = None
        self._tool_status = "completed" if not is_error else "error"

        if self._live:
            self._live.update(self._build_display())

        if is_error:
            self.console.print(f"  [red]![/red] {escape(tool_name.lower())} failed", style=THEME_DIM)
            if output:
                # Show first 100 chars of error
                error_preview = str(output)[:100].replace("\n", " ")
                self.console.print(f"    {escape(error_preview)}", style=THEME_DIM)

    def step_finish(self, cost: float, tokens: dict[str, Any]) -> None:
        """Display step completion with usage stats."""
        input_tokens = tokens.get("input", 0)
        output_tokens = tokens.get("output", 0)
        reasoning_tokens = tokens.get("reasoning", 0)
        cache = tokens.get("cache", {})
        cache_read = cache.get("read", 0)
        cache_write = cache.get("write", 0)

        token_parts = []
        if input_tokens > 0:
            token_parts.append(f"{input_tokens:,}in")
        if output_tokens > 0:
            token_parts.append(f"{output_tokens:,}out")
        if reasoning_tokens > 0:
            token_parts.append(f"{reasoning_tokens:,}rsn")
        if cache_read > 0:
            token_parts.append(f"{cache_read:,}cr")
        if cache_write > 0:
            token_parts.append(f"{cache_write:,}cw")

        token_summary = "/".join(token_parts)

        if cost > 0.001:
            self.console.print(f"  [dim]step: {token_summary} ${cost:.4f}[/dim]")
        elif token_parts:
            self.console.print(f"  [dim]step: {token_summary}[/dim]")

    def usage(self, usage_metadata: dict[str, Any]) -> None:
        self.session_summary(usage_metadata)

    def session_summary(self, usage_metadata: dict[str, Any]) -> None:
        """Display session usage summary."""
        input_tokens = usage_metadata.get("input_tokens", 0)
        output_tokens = usage_metadata.get("output_tokens", 0)
        reasoning_tokens = usage_metadata.get("reasoning_tokens", 0)
        cache_read = usage_metadata.get("cache_read_tokens", 0)
        cache_write = usage_metadata.get("cache_creation_tokens", 0)
        total_cost = usage_metadata.get("cost", 0)

        if input_tokens > 0 or output_tokens > 0 or total_cost > 0:
            self.console.print()
            self.console.print("  [dim]Session Summary[/dim]")

            if input_tokens > 0:
                self.console.print(f"  [dim]  input: {input_tokens:,} tokens[/dim]")
            if output_tokens > 0:
                self.console.print(f"  [dim]  output: {output_tokens:,} tokens[/dim]")
            if reasoning_tokens > 0:
                self.console.print(f"  [dim]  reasoning: {reasoning_tokens:,} tokens[/dim]")
            if cache_write > 0:
                self.console.print(f"  [dim]  cache write: {cache_write:,} tokens[/dim]")
            if cache_read > 0:
                self.console.print(f"  [dim]  cache read: {cache_read:,} tokens[/dim]")

            if total_cost > 0:
                self.console.print(f"  [dim]  total cost: ${total_cost:.4f}[/dim]")

    def session_status(self, status_type: str) -> None:
        """Update session status."""
        self._session_status = status_type
        if self._live:
            self._live.update(self._build_display())

    def thinking(self, text: str) -> None:
        """Display thinking text (for compatibility with ClaudeUI)."""
        # For streaming, we use update_text instead
        # This is a fallback for non-streaming scenarios
        if not self._live and self.verbose and len(text) > 20:
            display_text = text[:100].replace("\n", " ").strip()
            if len(text) > 100:
                display_text += "..."
            self.console.print(f"  .. {escape(display_text)}", style=THEME_DIM)

    def success(self, script_path: str, local_path: str | None = None) -> None:
        """Display success message."""
        self.console.print()
        self.console.print(" [dim]decoding complete[/dim]")
        self.console.print(f" [dim]internal:[/dim] [white]{escape(script_path)}[/white]")
        if local_path:
            self.console.print(f" [dim]synced:[/dim]   [white]{escape(local_path)}[/white]")
        self.console.print()

    def error(self, message: str, *, unexpected: bool | None = None) -> None:
        """Display error message with Rich formatting support."""
        self.console.print()
        # Check if message already contains Rich markup (from format_error)
        plain = f" [dim]![/dim] [red]error:[/red] {escape(message)}"
        if message.startswith("[") and "[/" in message:
            # Message is already formatted with Rich markup; raw errors can look the same.
            try:
                self.console.print(message)
            except MarkupError:
                self.console.print(plain)
        else:
            self.console.print(plain)
        if unexpected is None:
            normalized = message.casefold()
            expected_markers = (
                "api error (401): no provider available",
                "no serving provider available",
                "auth error",
                "authentication failed",
                "invalid opencode model pairing",
                "model not found:",
                "does not support tool calling",
                "permission approval failed",
                "aborted",
            )
            unexpected = not any(marker in normalized for marker in expected_markers)
        if unexpected:
            self.console.print(f" [dim]{ERROR_CTA}[/dim]")

    def permission_requested(self, perm_type: str, title: str) -> None:
        """Display when a permission is requested."""
        self.console.print(f"  [yellow]?[/yellow] [dim]permission:[/dim] {escape(title)}", style=THEME_DIM)

    def permission_approved(self, perm_type: str) -> None:
        """Display when a permission is auto-approved."""
        self.console.print(f"  [green]✓[/green] [dim]auto-approved {perm_type}[/dim]")

    def todo_updated(self, todos: list) -> None:
        """Display todo list updates."""
        if not self.verbose or not todos:
            return

        icons = {
            "pending": "○",
            "in_progress": "›",
            "completed": "✓",
            "cancelled": "✗",
        }
        pending = sum(1 for t in todos if str(t.get("status", "")).lower() == "pending")
        done = sum(1 for t in todos if str(t.get("status", "")).lower() == "completed")
        active = [t for t in todos if str(t.get("status", "")).lower() == "in_progress"]

        summary_parts: list[str] = []
        if active:
            summary_parts.append(f"{len(active)} active")
        if pending:
            summary_parts.append(f"{pending} pending")
        if done:
            summary_parts.append(f"{done} done")
        summary = ", ".join(summary_parts) if summary_parts else f"{len(todos)} items"

        self.console.print(f"  [dim]todos[/dim] [white]{summary}[/white]")
        for t in todos[:14]:
            st = str(t.get("status", "pending")).lower()
            ic = icons.get(st, "·")
            line = (t.get("activeForm") or t.get("content") or "").strip() or "(empty)"
            if len(line) > 76:
                line = line[:73] + "..."
            self.console.print(f"      [dim]{ic}[/dim]  {escape(line)}")
        if len(todos) > 14:
            self.console.print(f"      [dim]… {len(todos) - 14} more[/dim]")
        self.console.print()

        if self._live:
            self._live.update(self._build_display())

    def file_edited(self, file_path: str) -> None:
        """Display when a file is edited."""
        short_path = self._truncate_path(file_path, 40)
        self.console.print(f"  [dim]✎[/dim] {escape(short_path)}", style=THEME_DIM)

    def session_busy(self) -> None:
        """Display busy indicator."""
        # This is handled by the live display spinner
        pass

    def session_idle(self) -> None:
        """Display idle state."""
        # Usually means we're done
        pass

    def session_diff(self, diffs: list) -> None:
        """Display file changes summary."""
        if not diffs:
            return

        total_add = sum(d.get("additions", 0) for d in diffs)
        total_del = sum(d.get("deletions", 0) for d in diffs)

        files_summary = f"{len(diffs)} file{'s' if len(diffs) > 1 else ''}"
        changes = []
        if total_add:
            changes.append(f"+{total_add}")
        if total_del:
            changes.append(f"-{total_del}")

        change_str = " ".join(changes) if changes else ""
        self.console.print(f"  [dim]diff:[/dim] {files_summary} {change_str}")

    def session_compacted(self) -> None:
        """Display context compaction notification."""
        self.console.print("  [dim]context compacted[/dim]")

    def session_retry(self, attempt: int, message: str) -> None:
        """Display retry status."""
        reason = message if message else "retrying..."
        self.console.print(f"  [yellow]⟳[/yellow] [dim]attempt {attempt}:[/dim] {escape(reason)}")

    def _summarize_input(self, tool_name: str, tool_input: dict) -> str:
        """Create a brief summary of tool input."""
        tool_lower = tool_name.lower()

        if tool_lower in ("todowrite", "todo_write", "write_todos", "update_todos"):
            todos = tool_input.get("todos", [])
            if isinstance(todos, list):
                return f"[dim]{len(todos)} item(s)[/dim]"
            return "[dim]todos[/dim]"
        if tool_lower == "call_mcp_tool":
            mn = tool_input.get("name") or tool_input.get("server") or tool_input.get("tool")
            if isinstance(mn, str) and mn:
                return f"[dim]{escape(mn[:70])}{'…' if len(mn) > 70 else ''}[/dim]"
            return ""
        if tool_lower.startswith("mcp"):
            keys = ("url", "path", "file_path", "command", "query", "pattern", "browserTab", "tabId", "text")
            for k in keys:
                v = tool_input.get(k)
                if isinstance(v, str) and v.strip():
                    vv = v.replace("\n", " ").strip()
                    cap = 72 if k in ("url", "path", "file_path") else 60
                    return f"[dim]{k}[/dim] [dim]{escape(vv[:cap])}{'…' if len(vv) > cap else ''}[/dim]"
            args = tool_input.get("arguments")
            if isinstance(args, str) and args.strip().startswith("{"):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = None
            if isinstance(args, dict):
                for k in keys:
                    v = args.get(k)
                    if isinstance(v, str) and v.strip():
                        vv = v.replace("\n", " ").strip()
                        return f"[dim]{k}[/dim] [dim]{escape(vv[:70])}{'…' if len(vv) > 70 else ''}[/dim]"
            blob = json.dumps(tool_input, default=str)
            if len(blob) > 90:
                return f"[dim]{escape(blob[:87])}…[/dim]"
            return f"[dim]{escape(blob)}[/dim]"

        if tool_lower in ("read", "file_read"):
            path = tool_input.get("path", tool_input.get("file_path", ""))
            return f"[dim]{escape(self._truncate_path(path))}[/dim]"
        elif tool_lower in ("write", "file_write", "edit"):
            path = tool_input.get("path", tool_input.get("file_path", ""))
            return f"[dim]→ {escape(self._truncate_path(path))}[/dim]"
        elif tool_lower in ("bash", "shell"):
            cmd = str(tool_input.get("command", ""))[:60]
            return f"[dim]$ {escape(cmd)}{'...' if len(cmd) >= 60 else ''}[/dim]"
        elif tool_lower in ("glob", "find"):
            pattern = tool_input.get("pattern", tool_input.get("query", ""))
            return f"[dim]'{escape(str(pattern))}'[/dim]"
        elif tool_lower in ("webfetch", "web_fetch"):
            url = str(tool_input.get("url", ""))[:50]
            return f"[dim]{escape(url)}{'...' if len(url) >= 50 else ''}[/dim]"
        elif tool_lower in ("websearch", "web_search"):
            q = str(tool_input.get("query", ""))[:50]
            return f"[dim]'{escape(q)}{'...' if len(q) >= 50 else ''}'[/dim]"

        return ""

    def _truncate_path(self, path: str, max_len: int = 50) -> str:
        """Truncate a path for display."""
        if len(path) <= max_len:
            return path
        return "..." + path[-(max_len - 3) :]

    def sync_started(self, dest_dir: str) -> None:
        """Display when file sync starts."""
        self.console.print(f"  [dim]⟳ sync: active → {escape(dest_dir)}[/dim]")

    def sync_flash(self, message: str) -> None:
        """Display a brief sync notification (silenced to reduce noise)."""
        # Silenced - too noisy when many files sync
        pass

    def sync_error(self, message: str) -> None:
        """Display a sync error."""
        self.console.print(f"  [dim]![/dim] [yellow]sync error:[/yellow] {escape(message)}")
