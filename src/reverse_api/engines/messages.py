"""Message persistence for engineer runs."""

import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

from ..paths import get_messages_path


class MessageStore:
    """Handles saving and loading messages for engineer runs."""

    def __init__(self, run_id: str, output_dir: str | None = None) -> None:
        self.run_id = run_id
        self.messages_path = get_messages_path(run_id, output_dir)
        self.on_tool_result: Callable[[str, bool, str | None], None] | None = None
        self.redact: Callable[[str], str] | None = None
        self._folder_ready = False  # made on the first write: reading a past run's log creates nothing

    def _get_timestamp(self) -> str:
        """Get current timestamp in ISO format."""
        return datetime.now().isoformat()

    def append(self, msg_type: str, content: Any, **kwargs: Any) -> None:
        """Append a message to the JSONL file."""
        message = {
            "timestamp": self._get_timestamp(),
            "type": msg_type,
            "content": content,
            **kwargs,
        }
        if not self._folder_ready:
            self.messages_path.parent.mkdir(parents=True, exist_ok=True)
            self._folder_ready = True
        if self.redact:
            from ..privacy.vault import in_every_text

            # Its own keys stay: a short password may be the same word.
            told = {key: in_every_text(value, self.redact) for key, value in content.items()} if isinstance(content, dict) else None
            message["content"] = told if told is not None else in_every_text(content, self.redact)
        with open(self.messages_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(message) + "\n")

    def save_prompt(self, prompt: str, opening: bool = False) -> None:
        """Save a prompt; ``opening`` marks the first one of an engine run, fresh or resumed."""
        if opening:
            self.append("prompt", prompt, opening=True)
        else:
            self.append("prompt", prompt)

    def save_tool_start(self, tool_name: str, tool_input: dict, call_id: str | None = None) -> None:
        """Save a tool start event; ``call_id`` ties its result to it."""
        self.append("tool_start", {"name": tool_name, "input": tool_input, **({"call_id": call_id} if call_id else {})})

    def save_tool_result(self, tool_name: str, is_error: bool = False, output: str | None = None, call_id: str | None = None) -> None:
        """Save a tool result event."""
        if self.on_tool_result is not None:
            self.on_tool_result(tool_name, is_error, output)
        self.append(
            "tool_result",
            {"name": tool_name, "is_error": is_error, "output": output, **({"call_id": call_id} if call_id else {})},
        )

    def save_thinking(self, text: str) -> None:
        """Save Claude's thinking/response text."""
        self.append("thinking", text)

    def save_todos(self, todos: list) -> None:
        """Persist a todo list snapshot (e.g. Cursor / agent todo tools)."""
        self.append("todos", todos)

    def save_error(self, error: str) -> None:
        """Save an error event."""
        self.append("error", error)

    def save_result(self, result: dict[str, Any]) -> None:
        """Save the final result."""
        self.append("result", result)

    def load(self) -> list[dict[str, Any]]:
        """Load all messages from the JSONL file."""
        if not self.messages_path.exists():
            return []
        messages = []
        # Decode each record independently: one corrupt/legacy-encoded line,
        # or a JSON value that is not a message object, must not make all the
        # surrounding valid history unreadable.
        with open(self.messages_path, "rb") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        message = json.loads(line.decode("utf-8"))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if isinstance(message, dict):
                        messages.append(message)
        return messages

    @classmethod
    def exists(cls, run_id: str, output_dir: str | None = None) -> bool:
        """Check if messages exist for a run."""
        from ..paths import get_messages_path

        return get_messages_path(run_id, output_dir).exists()
