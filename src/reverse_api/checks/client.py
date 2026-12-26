"""What the agent hears when it reports its client as done: what rae can see is wrong, while it can still fix it."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from .report import read_report
from .secrets import format_findings, scan_output_dir, without_secrets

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
        "{message}. Read every key of the raw answer for one item that has no value, then look at that item on the site: when the value is there,"
        " even under another name, read it; when it is not, say so in the field's note."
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
    " selectors or words you guess. Bare numbers such as 1 2 3, or arrows, are paging. If the browser does not work, read the"
    " raw page the same way, and look for another proof than `page_end`."
)
_LOOK_IN_CAPTURE = (
    "Read what surrounds the items in the captured response: a total, a page count, a cursor, a next link; and the page's own HTML"
    " when the capture has it."
)
_PAGE_NOT_OPENED = (
    "The report's `page_end` check is about the page as a browser shows it, and this run has not used its browser: the raw HTML can"
    " hold only the first items. Open the page, wait for the list, count its items and compare with the client's, then read the text"
    " after the last one. If the browser does not work, leave `complete` null."
)


class ClientCheck:
    """One per run: each flaw is named once, so that an agent which cannot do better is not held for ever. Without a client
    there is nothing to record, however often it asks."""

    def __init__(self, client: Path, report_path: Path | None, *, has_browser: bool, page_seen: Callable[[], bool] = lambda: True) -> None:
        self.client = client
        self.scripts_dir = client.parent
        self.look = _LOOK_IN_BROWSER if has_browser else _LOOK_IN_CAPTURE
        self.report_path = report_path
        self.page_seen = page_seen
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
        seen = self.page_seen()
        report, warnings = read_report(self.report_path, self.scripts_dir, page_seen=seen)
        advice = dict(_ADVICE)
        check = ((report or {}).get("items") or {}).get("check")
        if not seen and check and check["method"] == "page_end" and "page_not_opened" not in self._asked:
            # A second question on the same list: the first may be what brought this answer.
            advice["completeness_unverified"] = _PAGE_NOT_OPENED
            self._asked.discard("completeness_unverified")
            self._asked.add("page_not_opened")
        new = [w for w in warnings if w["code"] in advice and w["code"] not in self._asked]
        self._asked.update(w["code"] for w in new)

        def said(warning: dict[str, str]) -> str:
            message = warning["message"][:1].upper() + warning["message"][1:]
            return advice[warning["code"]].format(path=self.report_path, look=self.look, message=message)

        return [said(warning) for warning in new]
