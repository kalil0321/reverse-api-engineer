"""What the agent hears when it reports its client as done: what rae can see is wrong, while it can still fix it."""

from __future__ import annotations

from pathlib import Path

from .run_report import read_report
from .secret_scan import format_findings, scan_output_dir

_SECRET_ROUNDS = 2

_ADVICE = {
    "report_missing": "There is no run report at {path}. Write it, then call this again.",
    "report_unreadable": "The run report at {path} is not one JSON object. Write it again with code (json.dump), not by hand.",
    "secret_in_report": "The run report holds a credential. Replace its value with a placeholder.",
    "html_in_values": "{message}. Clean these values in the client, run it again and take the sample from that run.",
    "wrong_values": "{message}. Split or clean these values in the client, or leave the field empty where the site has no such value.",
    "mostly_empty_fields": (
        "{message}. Look on the site itself at one item that has no value: when it is there, read it; when it is not, say so in the field's note."
    ),
    "sample_missing": "The report's `sample` is empty although the client returned items. Fill it from the client's output with code.",
    "completeness_unverified": (
        "{message}. Do both of these now, even if you already searched for paging:\n"
        "  1. Read the rendered page as text from its last item to its end, with a snapshot or the page's innerText rather than"
        " selectors or words you guess. Bare numbers such as 1 2 3, or arrows, are paging.\n"
        "  2. Ask the site for a second page in each usual form: ?page=2, /page/2, ?p=2, ?offset=N, or the API's own parameter,"
        " and compare the items with the first page's.\n"
        "If either gives new items, make the client read every page. Then fill `pagination` and `items.check` with what came back."
        " If nothing shows more and nothing proves the end, leave `complete` null: that is a valid answer."
    ),
}


class ClientCheck:
    """One per run: each thing is asked for once, so that an agent which cannot do better is not held for ever."""

    def __init__(self, scripts_dir: Path, report_path: Path | None) -> None:
        self.scripts_dir = scripts_dir
        self.report_path = report_path
        self._asked: set[str] = set()
        self._secret_rounds = 0

    def left_to_do(self) -> str | None:
        """What to fix before the client counts as checked, or None."""
        found = [*self._secrets(), *self._report()]
        if not found:
            return None
        listed = "\n".join(f"- {item}" for item in found)
        then = "Fix this, run the client again if it changed, update the report, then call this tool again."
        return f"Not recorded yet. rae read what you wrote and found:\n{listed}\n{then}"

    def _secrets(self) -> list[str]:
        if self._secret_rounds >= _SECRET_ROUNDS:
            return []
        try:
            findings = scan_output_dir(self.scripts_dir)
        except Exception:  # the scan at the end of the run says it
            return []
        if not findings:
            return []
        self._secret_rounds += 1
        return [
            f"{format_findings(findings)}. Move the value to `.env`, or, when it is a key in the site's own public script, have the client"
            " read it from that script each time it runs. As it is, the whole run counts as failed."
        ]

    def _report(self) -> list[str]:
        if self.report_path is None:
            return []
        _, warnings = read_report(self.report_path, self.scripts_dir)
        new = [w for w in warnings if w["code"] in _ADVICE and w["code"] not in self._asked]
        self._asked.update(w["code"] for w in new)
        return [_ADVICE[w["code"]].format(path=self.report_path, message=w["message"][:1].upper() + w["message"][1:]) for w in new]
