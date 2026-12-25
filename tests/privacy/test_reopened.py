"""Runs made before, by another version or with the other setting, and runs that stop halfway."""

import asyncio
import errno
import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from reverse_api.config import ConfigManager
from reverse_api.engines.runner import run_engine
from reverse_api.privacy import run as privacy
from reverse_api.runs import context
from reverse_api.runs.session import SessionManager
from tests.fake_secrets import fake_secret
from tests.privacy.test_engines import DRIVERS, ENGINEERS, RUN, build


@pytest.fixture(autouse=True)
def _default():
    yield
    privacy.choose(False)


@pytest.mark.parametrize("sdk", ENGINEERS)
def test_a_reopened_engineer_is_told_where_the_masked_recording_is(tmp_path, sdk):
    sent = []

    async def typed():
        return "add paging"

    async def look(eng):
        sent.append((await eng._opening_message("the brief"), str(eng._shown_har), eng._shown_har.is_file()))

    eng = build(sdk, tmp_path, look)
    eng.resume_session, eng._prompt_follow_up = "s1", typed
    run_engine(eng)
    ((message, shown, there),) = sent
    assert message.startswith("add paging") and shown in message and there and "hidden from you" in message


@pytest.mark.parametrize("sdk", DRIVERS)
def test_a_reopened_agent_keeps_the_recording_of_its_earlier_stretch(tmp_path, sdk):
    secret, sent = fake_secret("a7Q"), []

    async def look(eng):
        earlier = eng.work_dir / "earlier-capture" / "recording.har"
        sent.append((eng._work_dir_note(), str(earlier), earlier.read_text()))

    eng = build(sdk, tmp_path, look, mode="agent", agent_provider="auto", secret=secret)
    eng.resume_session, eng.mcp_run_id = "s1", f"{RUN}-1"
    run_engine(eng)
    ((note, earlier, held),) = sent
    assert earlier in note and str(tmp_path / "har") not in note and secret not in held and "hidden_" in held


def test_a_run_reopened_with_its_credentials_shown_is_told_so(tmp_path):
    privacy.choose(True)
    notes = []
    eng = build("claude", tmp_path, lambda eng: notes.append(eng._work_dir_note()))
    eng.resume_session = "s1"
    run_engine(eng)
    assert str(eng.har_path) in notes[0] and "hidden from you" not in notes[0]


def _old_env(eng, secret):
    env = eng.scripts_dir / ".env"
    env.parent.mkdir(parents=True, exist_ok=True)
    env.write_text(f"# mine\nACME_SID={secret}\nACME_LANG=en\n")
    return env


@pytest.mark.parametrize("rewritten", [False, True])
def test_the_env_file_of_an_older_client_survives(tmp_path, rewritten):
    secret = fake_secret("b8R")  # not in the recording

    async def look(eng):
        stand_in = (await eng._mask_answer({"tool_name": "Bash", "tool_input": {}, "tool_response": env.read_text()}, None, None))
        shown = stand_in["hookSpecificOutput"]["updatedToolOutput"]
        assert secret not in shown
        if rewritten:
            env.write_text(shown + "ACME_NEW=1\n")

    eng = build("claude", tmp_path, look)
    env = _old_env(eng, secret)
    before = env.read_text()
    assert run_engine(eng).failure is None
    assert env.read_text() == before + ("ACME_NEW=1\n" if rewritten else "")


@pytest.mark.parametrize("stop", [KeyboardInterrupt, RuntimeError])
def test_a_run_cut_short_leaves_a_client_with_its_values_and_no_vault(tmp_path, app_dir, stop):
    secret = fake_secret("a7Q")

    async def look(eng):
        (eng.scripts_dir / ".env").write_text(f"ACME_SID={eng.privacy.vault.hide(secret, 'sid')}\n")
        raise stop

    eng = build("claude", tmp_path, look, secret=secret)
    if stop is KeyboardInterrupt:
        assert run_engine(eng).stopped == "interrupted"
    else:
        with pytest.raises(RuntimeError):
            run_engine(eng)
    assert (eng.scripts_dir / ".env").read_text() == f"ACME_SID={secret}\n"
    assert not list((app_dir / "vaults").iterdir()) and not eng.work_dir.exists()


def test_a_ctrl_c_while_the_recording_is_masked_is_an_interrupted_run(tmp_path, app_dir, monkeypatch):
    def stopped(*_):
        raise KeyboardInterrupt

    monkeypatch.setattr("reverse_api.privacy.run.masked_copy", stopped)
    assert run_engine(build("claude", tmp_path, lambda eng: pytest.fail("the model ran"))).stopped == "interrupted"
    assert not list((app_dir / "vaults").iterdir())


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EROFS, errno.EACCES])
def test_a_run_that_cannot_hide_them_does_not_start(tmp_path, app_dir, monkeypatch, code):
    def full(*_):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr("reverse_api.privacy.run.masked_copy", full)
    outcome = run_engine(build("codex", tmp_path, lambda eng: pytest.fail("the model ran")))
    assert outcome.result is None and os.strerror(code) in outcome.failure and "--show-credentials" in outcome.failure
    assert outcome.failed()["error_kind"] == "engine_failure" and not list((app_dir / "vaults").iterdir())


def test_a_recording_too_large_to_check_is_not_quietly_missing(tmp_path, monkeypatch):
    monkeypatch.setattr("reverse_api.privacy.capture._LARGEST", 10)
    outcome = run_engine(build("claude", tmp_path, lambda eng: pytest.fail("the model ran")))
    assert "too large" in outcome.failure


def test_two_runs_at_once_keep_to_their_own_values(tmp_path, app_dir):
    both, results = threading.Barrier(2, timeout=30), {}

    def go(name):
        secret = fake_secret(name)

        async def look(eng):
            both.wait()
            (eng.scripts_dir / ".env").write_text(f"SID={eng.privacy.vault.hide(secret, 'sid')}\n")
            both.wait()

        eng = build("claude", tmp_path / name, look, secret=secret)
        run_engine(eng)
        results[name] = (eng.scripts_dir / ".env").read_text() == f"SID={secret}\n"

    threads = [threading.Thread(target=go, args=(name,)) for name in ("a7Q", "b8R")]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert results == {"a7Q": True, "b8R": True} and not list((app_dir / "vaults").iterdir())


def test_the_copy_next_to_the_project_gets_the_values(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    secret = fake_secret("a7Q")

    async def look(eng):
        deadline = time.time() + 20
        while eng.sync.watcher is None and time.time() < deadline:
            time.sleep(0.05)
        (eng.scripts_dir / "api_client.py").write_text("x = 1\n")
        (eng.scripts_dir / ".env").write_text(f"SID={eng.privacy.vault.hide(secret, 'sid')}\n")

    eng = build("codex", tmp_path / "runs", look, secret=secret)
    eng.enable_sync = True
    run_engine(eng)
    copies = list((project / "scripts").rglob("*"))
    assert [p.read_text() for p in copies if p.name == ".env"] == [f"SID={secret}\n"]
    assert not [p for p in copies if ".tmp" in p.name]


def test_a_saved_configuration_without_the_setting_hides_them(tmp_path):
    path = tmp_path / "config.json"
    old = {"sdk": "codex", "real_time_sync": False, "removed_long_ago": {"a": 1}}
    path.write_text(json.dumps(old))
    config = ConfigManager(path)
    assert privacy.wanted(config) and config.get("sdk") == "codex"
    config.set("output_language", "go")
    assert json.loads(path.read_text()) == {**old, "output_language": "go"}
    config.set("hide_credentials", False)
    assert not privacy.wanted(ConfigManager(path)) and json.loads(path.read_text())["removed_long_ago"] == {"a": 1}


def test_an_older_history_reopens_and_re_engineers(tmp_path, monkeypatch):
    """An entry as v0.19.0 wrote it: a session with no mark of where or how it ran."""
    secret, asked = fake_secret("a7Q"), {}
    har = build("claude", tmp_path, None, secret=secret).har_path
    entry = {
        "run_id": RUN, "prompt": "the jobs", "timestamp": "2026-12-20 10:00:00", "url": None, "model": "claude-sonnet-5-5",
        "mode": "manual", "sdk": "claude", "output_mode": "client", "usage": {"estimated_cost_usd": 0.4},
        "paths": {"har_dir": str(har.parent)},
        "sdk_session": {"mode": "engineer", "sdk": "claude", "model": "claude-sonnet-5-5", "output_dir": str(tmp_path), "id": "s1", "cost": 0.4},
    }  # fmt: skip
    history = tmp_path / "history.json"
    history.write_text(json.dumps([entry]))
    monkeypatch.setattr(context, "session_manager", SessionManager(history))

    def ran(eng):
        asked.update(resume=eng.resume_session, har=eng.har_path, hidden=eng.privacy is not None)
        assert eng._shown_har.is_file() and secret not in eng._shown_har.read_text()

    from reverse_api.engines.claude.engineer import ClaudeEngineer
    from reverse_api.runs.engineering import run_engineer

    async def analyze(self):
        ran(self)
        return {}

    monkeypatch.setattr(ClaudeEngineer, "analyze_and_generate", analyze)
    run = context.session_manager.get_run(RUN)
    run_engineer(RUN, output_dir=str(tmp_path), interactive=False, local_copy=False, resume=run)
    assert asked == {"resume": "s1", "har": har, "hidden": True}
    run_engineer(RUN, prompt="again", output_dir=str(tmp_path), interactive=False, local_copy=False)
    assert asked["resume"] is None and asked["har"] == har


@pytest.mark.skipif(sys.platform == "win32", reason="no SIGINT to one process")
def test_a_real_ctrl_c_fills_the_env_file(tmp_path, app_dir):
    secret = fake_secret("a7Q")
    program = """
import asyncio, signal, sys
from pathlib import Path
from tests.privacy.test_engines import build
from reverse_api.engines.runner import run_engine
signal.signal(signal.SIGINT, signal.default_int_handler)  # a shell has the jobs it puts in the background ignore it
async def look(eng):
    (eng.scripts_dir / ".env").write_text("SID=" + eng.privacy.vault.hide(sys.argv[2], "sid") + "\\n")
    print("ready", flush=True)
    await asyncio.sleep(60)
print(run_engine(build("codex", Path(sys.argv[1]), look, secret=sys.argv[2])).stopped, flush=True)
"""
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    started = subprocess.Popen([sys.executable, "-c", program, str(tmp_path), secret], stdout=subprocess.PIPE, text=True, cwd=root)
    while (line := started.stdout.readline().strip()) != "ready":
        assert started.poll() is None, line
    started.send_signal(signal.SIGINT)
    said, _ = started.communicate(timeout=60)
    assert said.split()[-1] == "interrupted"
    assert (tmp_path / "scripts" / RUN / ".env").read_text() == f"SID={secret}\n"
    assert not list((app_dir / "vaults").iterdir())


def test_a_later_turn_of_the_session_gets_its_values_too(tmp_path):
    secret, seen = fake_secret("a7Q"), []

    async def look(eng):
        env = eng.scripts_dir / ".env"
        for name in ("SID", "ACME_SID"):
            env.write_text(f"{name}={eng.privacy.vault.hide(secret, 'sid')}\n")
            deadline = time.time() + 20
            while secret not in env.read_text() and time.time() < deadline:
                await asyncio.sleep(0.05)
            seen.append(env.read_text())

    run_engine(build("claude", tmp_path, look, secret=secret))
    assert seen == [f"SID={secret}\n", f"ACME_SID={secret}\n"]


def _reopen(tmp_path, sdk, session, said):
    context.session_manager.add_run(RUN, "the jobs")
    context.session_manager.update_run(RUN, sdk_session=session)
    eng = build(sdk, tmp_path, lambda eng: None)
    eng.resume_session = "s1"
    eng.ui.console.print = lambda *text, **_: said.append(" ".join(map(str, text)))
    return [warning["code"] for warning in run_engine(eng).notes.warnings]


@pytest.mark.parametrize("sdk", ENGINEERS)
def test_a_conversation_made_with_the_credentials_shown_is_named(tmp_path, sdk):
    said = []
    assert "credentials_in_earlier_turns" in _reopen(tmp_path, sdk, {"id": "s1", "sdk": sdk}, said)
    assert any("earlier turns" in line for line in said)
    said.clear()
    assert "credentials_in_earlier_turns" not in _reopen(tmp_path, sdk, {"id": "s1", "sdk": sdk, "hidden": True}, said)
    assert not any("earlier turns" in line for line in said)


def test_a_session_remembers_whether_every_turn_hid_them(tmp_path):
    from reverse_api.runs.records import session_recorder

    context.session_manager.add_run(RUN, "the jobs")

    def look(eng):
        eng._record_session("s1")

    def saved():
        return context.session_manager.get_run(RUN)["sdk_session"]

    def go(resume=None):
        eng = build("claude", tmp_path, look)
        eng.resume_session, eng.on_session = resume, session_recorder(RUN, "engineer", "claude", None, str(tmp_path))
        return "credentials_in_earlier_turns" in [warning["code"] for warning in run_engine(eng).notes.warnings]

    go()
    assert saved()["hidden"] is True and saved()["id"] == "s1"
    go("s1")
    assert saved()["hidden"] is True
    privacy.choose(True)
    assert not go("s1")
    assert "hidden" not in saved() and saved()["id"] == "s1"
    privacy.choose(False)
    assert go("s1")


def test_a_session_reopened_under_another_id_keeps_its_past(tmp_path):
    from reverse_api.runs.records import session_recorder

    context.session_manager.add_run(RUN, "the jobs")
    context.session_manager.update_run(RUN, sdk_session={"id": "s1", "sdk": "claude"})
    eng = build("claude", tmp_path, lambda eng: eng._record_session("s2"))
    eng.resume_session, eng.on_session = "s1", session_recorder(RUN, "engineer", "claude", None, str(tmp_path))
    run_engine(eng)
    saved = context.session_manager.get_run(RUN)["sdk_session"]
    assert saved["id"] == "s2" and "hidden" not in saved
