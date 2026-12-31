"""Why a client gave no answer, read in what it printed."""

from __future__ import annotations

import re

_CODES = r"(?:401|403|407|429)"
_REFUSED_RE = re.compile(
    rf"(?i)\b(?:HTTP(?:/[\d.]+)?|status|code|error)\W{{0,3}}(?:(?:code|error)\W{{0,3}})?{_CODES}\b"
    rf"|\b{_CODES}\W{{1,3}}(?:client error|forbidden|unauthori[sz]ed|too many)"
    rf"|\b(?:got|gave|returned|sent|with|received|refused|blocked|answered|responded)\W{{1,3}}(?:an? )?(?:HTTP )?{_CODES}\b|\({_CODES}[,)]"
    r"|access denied|captcha|just a moment|verify (?:that )?you are|not a robot|unusual traffic|pardon our interruption|too many requests"
    r"|rate.?limited|rate limit (?:reached|exceeded|hit)|check meant for a person"
    r"|(?:site's|browser|bot|human|security) (?:check|challenge|verification)\b"
    r"|(?:cookies?|session|sign-?in|log-?in|token|clearance) (?:has |have |is |are )?(?:probably )?expired"
    r"|(?:sign|log)(?:ed)?[ -]?in (?:is |was )?required"
    r"|(?:not|no longer|must be|need to be) (?:signed|logged) in\b"
    r"|(?m:^\W*(?:error\W+)?(?:forbidden|unauthori[sz]ed|not authori[sz]ed)(?: access| request)?(?:[:.,;!]|\W*$))"
)
_SILENT_RE = re.compile(
    r"(?i)timed?[ -]?out|(?:could not|couldn't|cannot) (?:resolve|connect)"
    r"|name or service not known|nodename nor servname|no such host|getaddrinfo|no address associated"
    r"|name ?resolution|connection (?:refused|reset|aborted|error|closed)|failed to establish|temporarily unavailable|remote end closed"
    r"|\bE(?:CONNREFUSED|CONNRESET|NOTFOUND|AI_AGAIN|TIMEDOUT|HOSTUNREACH|NETUNREACH)\b|\bERR_(?:NAME_NOT|CONNECTION|INTERNET|ADDRESS_UNREACHABLE)"
    r"|\bWinError 1(?:005[0-4]|006[0145]|100[1-4])\b|actively refused it"
    r"|\b5\d\d\W{1,3}(?:server error|bad gateway|service|gateway|internal)"
    r"|\b(?:HTTP(?:/[\d.]+)?|status|code|HTTP error)\W{0,3}(?:code\W{0,3})?5\d\d\b"
)
_NOT_JSON_RE = re.compile(
    r"JSONDecodeError|is not valid JSON|Unexpected (?:token .{1,3}|end of) .*JSON|invalid character .* looking for"
)
_NOT_FOUND_RE = re.compile(
    r"(?i)\b(?:HTTP(?:/[\d.]+)?|status|code|error)\W{0,3}(?:(?:code|error)\W{0,3})?(?:404|410)\b|\b404\W{1,3}(?:client error|not found)"
)
_ARGUMENTS_RE = re.compile(
    r"(?i)arguments? (?:are|is) required|required arguments?|missing (?:required )?(?:argument|option|parameter)|unrecognized arguments"
    r"|expected (?:one|at least one) argument|(?m:^usage: )"
)
# A fault of the code, whatever word it names, and the lines of code a traceback quotes.
_CODE_FAULT_RE = re.compile(r"(?m)^(?:Uncaught )?(?:Key|Index|Type|Name|Attribute|Import|ModuleNotFound|Syntax|Reference|Range)Error\b.*$")
_QUOTED_CODE_RE = re.compile(r"(?m)^[ \t]+(?!.*\bE[A-Z]{4,}\b).*$")
_ERROR_LINE_RE = re.compile(r"(?:Uncaught )?(?:[\w.]+\.)?[A-Z]\w*(?:Error|Exception|Timeout|Refused)\b(?:: .*| \[.*|:?)?")
_NOISE_RE = re.compile(r"Node\.js v\d|at .*:\d+|[\W_]*$|\w+: (?:'E\w+'|-?\d+),?$|npm (?:notice|warn)", re.IGNORECASE)


def _quotes_code(output: str) -> bool:
    return "Traceback (most recent call last)" in output or re.search(r"(?m)^ +at .*:\d+:\d+\)?$", output) is not None


def why_it_failed(output: str) -> str:
    """"blocked", "unreachable" or "failed", from the end of what a client that stopped printed."""
    end = output[-3000:]
    if _quotes_code(output):
        end = _QUOTED_CODE_RE.sub("", end)
    end = _CODE_FAULT_RE.sub("", end)
    if _REFUSED_RE.search(end):
        return "blocked"
    return "unreachable" if _SILENT_RE.search(end) else "failed"


def wants_arguments(output: str) -> bool:
    return not _quotes_code(output) and _ARGUMENTS_RE.search(output[-3000:]) is not None


def tells_an_error(output: str) -> bool:
    """Whether what a client that ended well said on the side is that something went wrong."""
    if why_it_failed(output) != "failed" or _quotes_code(output):
        return True
    return re.search(r"(?i)(?<!\bno )(?<!\b0 )\b(?:\w*error|\w*exception|failed|failure|invalid|unable to|could not)\b", output[-3000:]) is not None


def last_words(output: str) -> str:
    """The line that says why a client stopped: the error a traceback ends with, else the last line that says something."""
    lines = [line.strip() for line in output[-20_000:].splitlines() if line.strip()]
    if _quotes_code(output):
        for line in reversed(lines):
            if _ERROR_LINE_RE.match(line):
                return line
    return next((line for line in reversed(lines) if not _NOISE_RE.match(line)), lines[-1] if lines else "")


def what_it_met(output: str) -> dict[str, str] | None:
    """What the site sent that the client could not read, when its fault shows it."""
    words = last_words(output)
    if _NOT_JSON_RE.search(words):
        return {"code": "not_json", "message": "the site sent something other than JSON, such as a web page"}
    if _NOT_FOUND_RE.search(words):
        return {"code": "not_found", "message": "an address the client calls is gone (404)"}
    if re.match(r"(?:Uncaught )?(?:Key|Index|Type|Attribute)Error\b", words):
        return {"code": "unexpected_answer", "message": "the client could not read an answer: the site may send it in another form"}
    return None
