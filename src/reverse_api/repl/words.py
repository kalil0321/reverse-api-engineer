"""What a session reads in a line of text or in a past run: a host, the user's own words, a duration."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from .describe import first_line

URL_IN_PROMPT = re.compile(r"https?://(?:[^/\s?#@]*@)?([^/\s?#]+)|\b((?:[\w-]+\.)+(?:com|io|co|ch|de|fr|uk|org|net|dev|ai|app|so|sh|eu|jobs))\b")


def host_in(prompt: str) -> str:
    m = URL_IN_PROMPT.search(prompt)
    return (m.group(1) or m.group(2) or "").rstrip(".,;:!)\"'") if m else ""


def user_words(prompt: Any) -> str:
    """What the user asked: the mission inside an agent's brief, the instructions or prompt inside an engineer's,
    else the message itself."""
    text = str(prompt or "")
    found = (
        re.search(r"<mission>(.*?)</mission>", text, re.DOTALL)
        or re.search(r"\nAdditional instructions:\n(.*?)(?:\n## |\Z)", text, re.DOTALL)
        or re.search(r"<user_prompt>(.*?)</user_prompt>", text, re.DOTALL)
    )
    words = (found.group(1) if found else text).strip()
    return words if len(words) <= 500 else first_line(words, 200)


RUN_PAUSE = 600  # seconds between two messages past which the run was waiting or set aside, not working


def run_durations(messages: list[dict[str, Any]]) -> list[float]:
    """Seconds a run had worked by each of its saved messages, without the long pauses of a resumed run."""
    total, last, worked = 0.0, None, []
    for msg in messages:
        try:
            stamp: datetime | None = datetime.fromisoformat(str(msg.get("timestamp")))
        except ValueError:
            stamp = None
        if stamp is not None:
            # A saved run can mix naive and offset-aware stamps; put them all in
            # UTC (a naive stamp counts as UTC already) so subtracting a mixed
            # pair yields a gap instead of raising TypeError.
            stamp = (
                stamp.astimezone(timezone.utc) if stamp.tzinfo is not None else stamp.replace(tzinfo=timezone.utc)
            )
            # An out-of-order stamp leaves `last` where it is, so the interval
            # after it is not counted a second time.
            if last is None or stamp > last:
                if last is not None and (gap := (stamp - last).total_seconds()) <= RUN_PAUSE:
                    total += gap
                last = stamp
        worked.append(total)
    return worked


def run_duration(messages: list[dict[str, Any]]) -> float:
    worked = run_durations(messages)
    return worked[-1] if worked else 0.0
