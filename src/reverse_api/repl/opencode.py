"""The session's display of an OpenCode run."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .ledger import Bridge, LedgerUI


class OpenCodeLedgerUI(LedgerUI):
    """Drop-in for OpenCodeUI while the session is open. OpenCode sends each text part whole again as it grows,
    with no end: a part is complete when another one starts, or a step, the result or an error comes."""

    def __init__(self, bridge: Bridge, verbose: bool = True) -> None:
        super().__init__(bridge, verbose=verbose)
        self._text = ""
        self._part: str | None = None

    def _settle(self) -> None:
        if self._text:
            self.view.stream_done(self._text)
            self._text = ""
            self._changed()
        self._part = None

    def update_text(self, text: str, delta: str | None = None, part_id: str | None = None) -> None:
        _ = delta  # the whole part is in text
        # Another part, by its id when OpenCode gives one; text that does not continue the part shown is one too.
        if self._text and ((part_id is not None and part_id != self._part) or not text.startswith(self._text)):
            self._settle()
        new, self._text, self._part = text[len(self._text) :], text, part_id
        if new:
            self.stream_text(new)

    def start_streaming(self) -> None:
        pass

    def stop_streaming(self) -> None:
        self._settle()

    def tool_start(self, tool_name: str, tool_input: dict | Any = None, call_id: str | None = None) -> None:
        self._settle()
        super().tool_start(tool_name, tool_input or {}, call_id=call_id)

    def success(self, script_path: str, local_path: str | None = None) -> None:
        self._settle()
        super().success(script_path, local_path)
        path = Path(script_path)
        if not self.b.verified and path.exists():
            # OpenCode has no tool to report a verified client, so no card: say where the client is instead.
            self.view.workspace(path.parent, Path(local_path).parent if local_path else None)

    def error(self, message: str, *, unexpected: bool | None = None) -> None:
        _ = unexpected
        self._settle()
        super().error(message)

    def session_summary(self, usage_metadata: dict[str, Any]) -> None:
        self.usage(usage_metadata)

    def server_started(self, package: str, base_url: str) -> None:
        self.progress(f"opencode started: {package} at {base_url}")

    def compatibility_warning(self, message: str) -> None:
        self.progress(f"opencode: {message}")

    def ollama_ready(self, model: str, started: bool = False) -> None:
        self.progress(f"ollama {'started' if started else 'connected'}, using {model}")

    def session_retry(self, attempt: int, message: str) -> None:
        self.progress(f"opencode retries (attempt {attempt}): {message}")

    def session_compacted(self) -> None:
        self.progress("opencode compacted the conversation to fit the model's context")

    # What the session already shows another way, or does not need: steps, the plan and the card.
    def health_check(self, health: dict[str, Any]) -> None:
        pass

    def session_created(self, session_id: str) -> None:
        pass

    def model_info(self, provider: str, model: str) -> None:
        pass

    def session_status(self, status_type: str) -> None:
        pass

    def step_finish(self, cost: float, tokens: dict[str, Any]) -> None:
        pass

    def permission_requested(self, perm_type: str, title: str) -> None:
        pass

    def permission_approved(self, perm_type: str) -> None:
        pass

    def file_edited(self, file_path: str) -> None:
        pass

    def session_diff(self, diffs: list) -> None:
        pass

    def session_busy(self) -> None:
        pass

    def session_idle(self) -> None:
        pass
