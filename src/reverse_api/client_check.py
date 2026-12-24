"""What the agent hears when it reports its client as done: what rae can see is wrong, while it can still fix it."""

from __future__ import annotations

from pathlib import Path

from .run_report import read_report
from .secret_scan import format_findings, scan_output_dir, without_secrets

_SECRET_ROUNDS = 2

_ADVICE = {
    "report_missing": "There is no run report at {path}. Write it, then call this again.",
    "report_unreadable": "The run report at {path} is not one JSON object. Write it again with code (json.dump), not by hand.",
    "incomplete_items": (
        "{message}. Find what the client leaves out (more pages, a filter, a cap on the page size) and fix it, or say in the report's"
        " `reason` why it cannot return the rest."
    ),
    "secret_in_report": "The run report holds a credential. Replace its value with a placeholder.",
    "html_in_values": "{message}. Clean these values in the client, run it again and take the sample from that run.",
    "wrong_values": "{message}. Split or clean these values in the client, or leave the field empty where the site has no such value.",
    "mostly_empty_fields": (
        "{message}. Look on the site itself at one item that has no value: when it is there, read it; when it is not, say so in the field's note."
    ),
    "sample_missing": "The report's `sample` is empty although the client returned items. Fill it from the client's output with code.",
    "completeness_unverified": (
        "{message}. Do both of these now, even if you already searched for paging:\n"
        "  1. {look}\n"
        "  2. Ask the site for a second page in each usual form: ?page=2, /page/2, ?p=2, ?offset=N, or the API's own parameter,"
        " and compare the items with the first page's.\n"
        "If either gives new items, make the client read every page. Then fill `pagination` and `items.check` with what came back:"
        " `page_end`, with the text after the last item, when it is all on one page."
        " If nothing shows more and nothing proves the end, leave `complete` null: that is a valid answer."
    ),
}

_LOOK_IN_BROWSER = (
    "Read the rendered page as text from its last item to its end, with a snapshot or the page's innerText rather than"
    " selectors or words you guess. Bare numbers such as 1 2 3, or arrows, are paging."
)
_LOOK_IN_CAPTURE = (
    "Read what surrounds the items in the captured response: a total, a page count, a cursor, a next link; and the page's own HTML"
    " when the capture has it."
)


class ClientCheck:
    """One per run: each thing is asked for once, so that an agent which cannot do better is not held for ever."""

    def __init__(self, client: Path, report_path: Path | None, *, has_browser: bool) -> None:
        self.client = client
        self.scripts_dir = client.parent
        self.look = _LOOK_IN_BROWSER if has_browser else _LOOK_IN_CAPTURE
        self.report_path = report_path
        self._asked: set[str] = set()
        self._secret_rounds = 0

    def left_to_do(self) -> str | None:
        """What to fix before the client counts as checked, or None."""
        found = [*self._client(), *self._report()]
        if not found:
            return None
        listed = "\n".join(f"- {item}" for item in found)
        report = " update the report," if self.report_path else ""
        then = f"Fix this, run the client again if it changed,{report} then call this tool again."
        answer = f"Not recorded yet. rae read what you wrote and found:\n{listed}\n{then}"
        return str(without_secrets(answer, self.scripts_dir))

    def _client(self) -> list[str]:
        if not self.client.is_file():
            if "client_missing" in self._asked:
                return []
            self._asked.add("client_missing")
            return [f"There is no client at {self.client}. Save it there: that is the file the user is given."]
        if self._secret_rounds >= _SECRET_ROUNDS:
            return []
        try:
            findings = scan_output_dir(self.client)
        except Exception:  # the scan at the end of the run says it
            return []
        if not findings:
            return []
        self._secret_rounds += 1
        return [
            f"{format_findings(findings)}. Move the value to `.env`, or, when it is a key in the site's own public script, have the client"
            " read it from that script each time it runs. A credential must not stay in the code."
        ]

    def _report(self) -> list[str]:
        if self.report_path is None:
            return []
        _, warnings = read_report(self.report_path, self.scripts_dir)
        new = [w for w in warnings if w["code"] in _ADVICE and w["code"] not in self._asked]
        self._asked.update(w["code"] for w in new)
        return [_ADVICE[w["code"]].format(path=self.report_path, look=self.look, message=w["message"][:1].upper() + w["message"][1:]) for w in new]
