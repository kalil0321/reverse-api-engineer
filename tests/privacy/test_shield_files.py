"""Which files the shield rewrites, and what the agent hears of those it could not check."""

import json
import os

import pytest

from reverse_api.privacy import capture
from reverse_api.privacy.masking import Masker
from reverse_api.privacy.shield import Shield
from reverse_api.privacy.vault import Vault
from tests.fake_secrets import fake_secret


@pytest.fixture
def call(tmp_path, monkeypatch):
    """One call through a shield, ``writes`` being what the server does before it answers ``says``."""
    monkeypatch.chdir(tmp_path)
    vault = Vault.create()
    shield = Shield(Masker(vault), None, tmp_path / "own", tmp_path / "temporary")

    def call(tool, given, writes=lambda: None, says="done", **result):
        shield.asked({"id": 1, "method": "tools/call", "params": {"name": tool, "arguments": given}})
        writes()
        return shield.answered({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": says}], **result}})

    call.secret, call.shield = fake_secret("a7Q"), shield
    call.held = json.dumps({"access_token": call.secret})
    yield call
    vault.destroy()


def _said(answer):
    return json.dumps(answer)


def test_a_file_an_answer_mentions_is_never_touched(call, tmp_path):
    mine = tmp_path / "mine.json"
    answer = call("take_snapshot", {}, lambda: mine.write_text(call.held), f"the page says {mine}")
    assert mine.read_text() == call.held and "error" not in answer


@pytest.mark.parametrize(
    ("tool", "key"),
    [
        ("upload_file", "filePath"),
        ("get_heapsnapshot_summary", "filePath"),
        ("browser_run_code_unsafe", "filename"),
        ("evaluate_script", "sourcePath"),
    ],
)
def test_a_file_a_call_reads_is_never_touched(call, tmp_path, tool, key):
    mine = tmp_path / "mine.json"
    mine.write_text(call.held)
    call(tool, {key: str(mine)}, lambda: os.utime(mine))
    assert mine.read_text() == call.held


def test_an_output_the_call_did_not_write_is_left_alone(call, tmp_path):
    for name in ("page.json", "page.network-response"):
        (tmp_path / name).write_text(call.held)
    call("get_network_request", {"responseFilePath": str(tmp_path / "page.json")})
    assert {(tmp_path / name).read_text() for name in ("page.json", "page.network-response")} == {call.held}


@pytest.mark.parametrize(
    ("tool", "given", "written"),
    [
        ("evaluate_script", {"filePath": "a.txt"}, "a.json"),
        ("take_snapshot", {"filePath": "a"}, "a.txt"),
        ("get_network_request", {"responseFilePath": "a.html"}, "a.network-response"),
        ("get_network_request", {"requestFilePath": "a.html"}, "a.network-request"),
        ("performance_stop_trace", {"filePath": "a.json"}, "a.json"),
        ("lighthouse_audit", {"outputDirPath": "."}, "report.html"),
        ("browser_evaluate", {"filename": "a.md"}, "a.md"),
        ("browser_network_request", {"filename": "a.txt"}, "a.txt"),
    ],
)
def test_the_output_a_call_wrote_is_masked(call, tmp_path, tool, given, written):
    path = tmp_path / written
    answer = call(tool, given, lambda: path.write_text(call.held), f"saved to {path}.")
    assert call.secret not in path.read_text() and "hidden_" in path.read_text() and "error" not in answer


def test_an_output_named_as_it_is_written_may_be_written_again(call, tmp_path):
    path = tmp_path / "a.json"
    path.write_text("older")
    for _ in range(2):
        assert "error" not in call("evaluate_script", {"filePath": "a.json"}, lambda: path.write_text(call.held), f"saved to {path}.")
        assert call.secret not in path.read_text()


def test_a_file_edited_beside_the_output_is_never_touched(call, tmp_path):
    beside = [tmp_path / "a.txt", tmp_path / "own" / "a.txt", tmp_path / "root" / "a.json"]
    for path in beside:
        path.parent.mkdir(exist_ok=True)
        path.write_text("older")
    call.shield.asked({"id": 7, "result": {"roots": [{"uri": (tmp_path / "root").as_uri().replace("file://", "file://LOCALHOST")}]}})
    edited = [path for path in beside if path.parent.name != "own"]
    given = {"filePath": "a.txt"}
    call("evaluate_script", given, lambda: [p.write_text(call.held) for p in [*edited, tmp_path / "a.json"]], f"saved to {tmp_path}/a.json.")
    assert {path.read_text() for path in edited} == {call.held} and call.secret not in (tmp_path / "a.json").read_text()


def test_a_file_that_was_there_and_the_agent_did_not_name_is_not_rewritten(call, tmp_path):
    path = tmp_path / "a.json"
    path.write_text("older")
    answer = call("evaluate_script", {"filePath": "a.txt"}, lambda: path.write_text(call.held), f"saved to {path}.")
    assert path.read_text() == call.held and "a.json" in answer["error"]["message"]


@pytest.mark.parametrize("before", [None, "older"])
@pytest.mark.parametrize(
    ("tool", "given", "written"),
    [
        ("lighthouse_audit", {"outputDirPath": "."}, "report.json"),
        ("evaluate_script", {"filePath": "a.json"}, "a.json"),
        ("browser_evaluate", {"filename": "a.json"}, "a.json"),
    ],
)
@pytest.mark.parametrize("failed", [True, False])
def test_a_file_the_answer_does_not_give_as_written_is_left_alone(call, tmp_path, tool, given, written, before, failed):
    path = tmp_path / written
    if before:
        path.write_text(before)
    says = f"could not write {path}" if failed else "done"
    answer = call(tool, given, lambda: path.write_text(call.held), says, isError=failed)
    assert path.read_text() == call.held
    said, whole = _said(answer), json.dumps(str(path))[1:-1]
    assert json.dumps(says)[1:-1] in said and "do not read" in said.lower() and whole in said.split(json.dumps(says)[1:-1])[1]


def test_a_call_refused_by_the_server_rewrites_nothing(call, tmp_path):
    path, own = tmp_path / "a.json", tmp_path / "own" / "log.txt"
    own.parent.mkdir()
    call.shield.asked({"id": 1, "method": "tools/call", "params": {"name": "evaluate_script", "arguments": {"filePath": "a.json"}}})
    for file in (path, own):
        file.write_text(call.held)
    answer = call.shield.answered({"jsonrpc": "2.0", "id": 1, "error": {"code": 1, "message": "no page"}})
    assert path.read_text() == call.held and call.secret not in own.read_text()
    assert answer["error"]["message"].startswith("no page") and "do not read" in answer["error"]["message"].lower()


def test_a_page_that_speaks_of_a_report_does_not_make_it_the_calls(call, tmp_path):
    path = tmp_path / "report.json"
    call("lighthouse_audit", {"outputDirPath": "."}, lambda: path.write_text(call.held), "the page says report.json")
    assert path.read_text() == call.held


def test_the_servers_choice_of_ending_may_be_written_again(call, tmp_path):
    path = tmp_path / "a.json"
    for _ in range(2):
        assert "error" not in call("evaluate_script", {"filePath": "a.txt"}, lambda: path.write_text(call.held), f"saved to {path}.")
        assert call.secret not in path.read_text()


def test_an_output_that_is_not_where_it_should_be_is_withheld(call):
    assert "error" in call("browser_evaluate", {"filename": "a.txt"}, says="- [Evaluation result](./a.txt)")


def test_a_relative_output_is_looked_for_in_the_agents_own_roots(call, tmp_path):
    root = tmp_path / "a root"
    root.mkdir()
    call.shield.asked({"id": 7, "result": {"roots": [{"uri": root.as_uri()}]}})
    call("browser_snapshot", {"filename": "a.md"}, lambda: (root / "a.md").write_text(call.held), "- [Snapshot](./a.md)")
    assert call.secret not in (root / "a.md").read_text()


def test_a_neighbour_of_a_masked_file_stays(call, tmp_path):
    neighbour = tmp_path / "a.json.masked"
    neighbour.write_text("mine")
    call("evaluate_script", {"filePath": "a.json"}, lambda: (tmp_path / "a.json").write_text(call.held), f"saved to {tmp_path / 'a.json'}.")
    assert neighbour.read_text() == "mine" and {p.name for p in tmp_path.iterdir() if p.is_file()} == {"a.json", "a.json.masked"}


def test_a_file_too_large_to_check_stays_and_the_agent_is_told(call, tmp_path, monkeypatch):
    monkeypatch.setattr(capture, "_LARGEST", 10)
    path = tmp_path / "a.json"
    answer = call("evaluate_script", {"filePath": "a.json"}, lambda: path.write_text(call.held), f"done, saved to {path}.")
    assert path.read_text() == call.held
    assert "done" in _said(answer) and "a.json" in _said(answer) and "do not read" in _said(answer).lower()


def test_a_compressed_trace_is_not_said_to_be_checked(call, tmp_path):
    path = tmp_path / "a.gz"
    answer = call("performance_stop_trace", {"filePath": "a.gz"}, lambda: path.write_bytes(b"\x1f\x8b\0"), f"saved to {path}.")
    assert "do not read" in _said(answer).lower()


@pytest.mark.parametrize("own", [False, True])
def test_an_answer_about_a_file_that_could_not_be_masked_is_withheld(call, tmp_path, monkeypatch, own):
    def refused(*_args):
        raise PermissionError("in use")

    monkeypatch.setattr(os, "replace", refused)
    monkeypatch.setattr("pathlib.Path.replace", refused)
    path = (tmp_path / "own" if own else tmp_path) / "a.json"
    path.parent.mkdir(exist_ok=True)
    answer = call("evaluate_script", {} if own else {"filePath": "a.json"}, lambda: path.write_text(call.held), f"saved to {path}.")
    assert "result" not in answer and "a.json" in answer["error"]["message"] and path.read_text() == call.held


def test_an_output_behind_a_link_is_withheld(call, tmp_path):
    (tmp_path / "a.json").symlink_to(tmp_path / "there")
    answer = call("evaluate_script", {"filePath": "a.json"}, lambda: (tmp_path / "there").write_text(call.held), f"saved to {tmp_path / 'a.json'}.")
    assert "error" in answer


def test_what_the_server_puts_in_its_temporary_folder_is_masked_there(call, tmp_path):
    report = tmp_path / "temporary" / "chrome-devtools-mcp-aB3xY9" / "report.html"
    profile = tmp_path / "temporary" / "puppeteer_dev_chrome_profile-x" / "Cookies"
    for path in (report, profile):
        path.parent.mkdir(parents=True)
    answer = call("lighthouse_audit", {}, lambda: [path.write_text(call.held) for path in (report, profile)], f"- {report}")
    assert json.dumps(str(report))[1:-1] in _said(answer) and call.secret not in report.read_text() and profile.read_text() == call.held


@pytest.mark.parametrize("tool,key", [("browser_evaluate", "filename"), ("evaluate_script", "filePath")])
@pytest.mark.parametrize("saved", [True, False])
def test_a_storage_key_applies_to_files_and_structured_answers(call, tmp_path, tool, key, saved):
    number = str(int(fake_secret("a"), 16)).ljust(18, "0")
    given = {"function": '() => localStorage.getItem("access_token")'}
    path = tmp_path / "value.json"
    if saved:
        given[key] = str(path)
        answer = call(tool, given, lambda: path.write_text(json.dumps(number)), f"saved to {path}")
        shown = json.loads(path.read_text())
    else:
        answer = call(tool, given, structuredContent={"data": {"result": number}})
        shown = answer["result"]["structuredContent"]["data"]["result"]
    assert "error" not in answer and number not in shown and call.shield.masker.vault.fill(shown) == number


def test_an_uncheckable_storage_file_is_preserved_and_the_answer_refused(call, tmp_path, monkeypatch):
    path = tmp_path / "value.json"
    given = {"function": '() => sessionStorage.getItem("access_token")', "filename": str(path)}
    monkeypatch.setattr(capture, "_LARGEST", 1)
    answer = call("browser_evaluate", given, lambda: path.write_text(call.held), f"saved to {path}")
    assert "error" in answer and "result" not in answer and path.read_text() == call.held
