"""A run's lifecycle: its sync, its result, and what a stopped run keeps."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from reverse_api.checks.report import RunNotes
from reverse_api.cli import runs as cli_runs
from reverse_api.engines.runner import RunOutcome, run_engine
from reverse_api.runs import capture, context


class Engine:
    """An engine whose run ends however ``end`` says."""

    cost_before = 0.0
    run_id, sdk = "run1", "claude"
    privacy = None
    usage_metadata: dict[str, Any] = {}
    budget_exceeded = False

    def _credentials_shown_by(self) -> str:
        return "a test"

    def __init__(self, end: Any) -> None:
        self.end = end
        self.steps: list[str] = []
        self.sync = SimpleNamespace(start=lambda: self.steps.append("start"), stop=lambda: self.steps.append("stop"))
        self.ui = MagicMock()
        self.work_dir = Path(tempfile.mkdtemp()) / "tmp" / "run1"

    def run_notes(self) -> RunNotes:
        return RunNotes()

    def _run_ended(self) -> None:
        self.steps.append("ended")

    async def analyze_and_generate(self) -> dict[str, Any] | None:
        self.steps.append("run")
        return await self.end()


PARTIAL = {"script_path": "/runs/scripts/r1/api_client.py", "usage": {"input_tokens": 5}}


async def finished() -> dict[str, Any]:
    return PARTIAL


async def raised_ctrl_c() -> None:
    exc = KeyboardInterrupt()
    exc.partial_result = PARTIAL  # type: ignore[attr-defined]
    raise exc


async def cancelled() -> None:
    exc = asyncio.CancelledError()
    exc.partial_result = PARTIAL  # type: ignore[attr-defined]
    raise exc


async def failed() -> None:
    return None


async def nothing_to_do() -> dict[str, Any]:
    return {}


async def sigint_while_cancelled() -> None:
    # Python 3.11+ turns a SIGINT cancellation into KeyboardInterrupt with the tagged CancelledError as context.
    cancel = asyncio.CancelledError()
    cancel.partial_result = PARTIAL  # type: ignore[attr-defined]
    try:
        raise cancel
    except asyncio.CancelledError:
        raise KeyboardInterrupt from None


async def crashed() -> None:
    raise RuntimeError("the SDK broke")


@pytest.mark.parametrize(
    "end,outcome",
    [
        (finished, RunOutcome(PARTIAL)),
        (raised_ctrl_c, RunOutcome(PARTIAL, "interrupted")),
        (cancelled, RunOutcome(PARTIAL, "cancelled")),
        (failed, RunOutcome(None)),
        (nothing_to_do, RunOutcome({})),
        (sigint_while_cancelled, RunOutcome(PARTIAL, "interrupted")),
    ],
)
def test_a_run_ends_with_its_result_and_its_sync_stopped(end, outcome):
    engine = Engine(end)
    assert run_engine(engine) == outcome  # type: ignore[arg-type]
    assert engine.steps == ["start", "run", "stop", "ended"]


def test_an_engine_crash_still_stops_the_sync():
    engine = Engine(crashed)
    with pytest.raises(RuntimeError, match="the SDK broke"):
        run_engine(engine)  # type: ignore[arg-type]
    assert engine.steps == ["start", "run", "stop", "ended"]


def test_an_agent_run_stopped_by_ctrl_c_says_so_once(tmp_path, monkeypatch, capsys):
    from reverse_api.config import ConfigManager
    from reverse_api.runs.session import SessionManager

    config = ConfigManager(tmp_path / "config.json")
    config.config.update({"sdk": "claude", "real_time_sync": False})
    monkeypatch.setattr(context, "config_manager", config)
    monkeypatch.setattr(context, "session_manager", SessionManager(tmp_path / "history.json"))
    engine = Engine(raised_ctrl_c)
    monkeypatch.setattr("reverse_api.engines.claude.agent.ClaudeAutoEngineer", lambda **_: engine)
    result = capture.run_auto_capture(prompt="p", output_dir=str(tmp_path), agent_provider="auto", interactive=False, headless=True)
    assert result is not None and result["error"] == "interrupted" and result["script_path"] == PARTIAL["script_path"]
    printed = [call.args[0] for call in engine.ui.console.print.call_args_list]
    assert sum("run aborted" in line for line in printed) == 1
    assert "run aborted" not in capsys.readouterr().out


def test_an_engineer_run_stopped_by_the_session_keeps_its_partial_result(tmp_path):
    from unittest.mock import patch

    from reverse_api.engines.runner import run_reverse_engineering

    with patch("reverse_api.engines.claude.engineer.ClaudeEngineer", return_value=Engine(cancelled)):
        result = run_reverse_engineering(run_id="r1", har_path=tmp_path / "recording.har", prompt="p")
    assert result == {**PARTIAL, "error": "interrupted", **RunNotes().fields()}


def engineer_setup(tmp_path, monkeypatch, end: Any, **config: Any) -> Any:
    from reverse_api.config import ConfigManager
    from reverse_api.runs.session import SessionManager

    settings = ConfigManager(tmp_path / "config.json")
    settings.config.update({"sdk": "claude", "real_time_sync": False, "output_dir": str(tmp_path), **config})
    history = SessionManager(tmp_path / "history.json")
    har = tmp_path / "har" / "run1" / "recording.har"
    har.parent.mkdir(parents=True)
    har.write_text("{}")
    history.add_run(run_id="run1", prompt="the jobs api", paths={"har_dir": str(har.parent)})
    monkeypatch.setattr(context, "config_manager", settings)
    monkeypatch.setattr(context, "session_manager", history)
    client = tmp_path / "scripts" / "run1" / "api_client.py"
    client.parent.mkdir(parents=True)
    client.write_text("print('jobs')\n")
    partial = {"script_path": str(client), "usage": {"input_tokens": 5, "estimated_cost_usd": 0.25}}

    async def stopped() -> None:
        exc = KeyboardInterrupt()
        exc.partial_result = partial  # type: ignore[attr-defined]
        raise exc

    async def done() -> dict[str, Any]:
        return partial

    monkeypatch.setattr("reverse_api.engines.claude.engineer.ClaudeEngineer", lambda **_: Engine({"stopped": stopped, "done": done}[end]))
    monkeypatch.chdir(tmp_path)
    return history, partial


@pytest.mark.parametrize("flag", ["--json", "--json-stream"])
def test_an_interrupted_engineer_json_run_is_reported_as_interrupted_with_what_it_did(tmp_path, monkeypatch, flag):
    import json

    from click.testing import CliRunner

    from reverse_api.cli import commands as cli

    _, partial = engineer_setup(tmp_path, monkeypatch, "stopped")

    result = CliRunner().invoke(cli.main, ["engineer", "run1", flag])

    documents = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    payload = documents[-1]
    assert result.exit_code == 1, result.output
    assert (payload["status"], payload["error_kind"]) == ("error", "interrupted")
    assert payload["script_path"] == partial["script_path"]
    if flag == "--json":
        assert len(documents) == 1


def test_a_stopped_engineer_run_is_recorded_and_not_copied(tmp_path, monkeypatch):

    history, partial = engineer_setup(tmp_path, monkeypatch, "stopped")

    result = cli_runs.run_engineer("run1", output_dir=str(tmp_path), interactive=False)

    assert result is not None and result["error"] == "interrupted"
    run = history.get_run("run1")
    assert run["paths"]["script_path"] == partial["script_path"] and run["usage"]["input_tokens"] == 5
    assert not (tmp_path / "scripts").exists() or [p.name for p in (tmp_path / "scripts").iterdir()] == ["run1"]


def test_a_finished_run_is_recorded_even_when_its_copy_fails(tmp_path, monkeypatch):

    history, partial = engineer_setup(tmp_path, monkeypatch, "done")
    monkeypatch.setattr("shutil.copy2", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr("reverse_api.runs.engineering.generate_folder_name", lambda prompt, **_: "jobs_api")

    with pytest.raises(OSError, match="disk full"):
        cli_runs.run_engineer("run1", output_dir=str(tmp_path), interactive=False)

    assert history.get_run("run1")["paths"]["script_path"] == partial["script_path"]


def test_manual_capture_hands_the_session_its_engineering_outcome(tmp_path, monkeypatch):
    from reverse_api.config import ConfigManager
    from reverse_api.runs.session import SessionManager

    monkeypatch.setattr(context, "config_manager", ConfigManager(tmp_path / "config.json"))
    monkeypatch.setattr(context, "session_manager", SessionManager(tmp_path / "history.json"))
    browser = MagicMock(stopped=False)
    browser.start.return_value = tmp_path / "recording.har"
    monkeypatch.setattr(capture, "_require_browser", lambda own_chrome: None)
    monkeypatch.setattr("reverse_api.browser.manual.ManualBrowser", lambda **_: browser)
    monkeypatch.setattr(capture, "run_engineer", lambda **_: {"error": "interrupted", "script_path": None})

    assert capture.run_manual_capture(prompt="p", url=None, reverse_engineer=True, output_dir=str(tmp_path)) == {
        "error": "interrupted",
        "script_path": None,
    }


def test_manual_capture_does_not_record_a_run_when_the_browser_fails_to_start(tmp_path, monkeypatch):
    from reverse_api.config import ConfigManager
    from reverse_api.runs.session import SessionManager

    monkeypatch.setattr(context, "config_manager", ConfigManager(tmp_path / "config.json"))
    history = SessionManager(tmp_path / "history.json")
    monkeypatch.setattr(context, "session_manager", history)

    class Browser:
        def __init__(self, **kwargs):
            self.stopped = False
            self.har_path = tmp_path / "never-written.har"

        def start(self, start_url=None):
            raise RuntimeError("launch failed")

    monkeypatch.setattr(capture, "_require_browser", lambda own_chrome: None)
    monkeypatch.setattr("reverse_api.browser.manual.ManualBrowser", Browser)

    with pytest.raises(RuntimeError, match="launch failed"):
        capture.run_manual_capture(prompt="p", url=None, reverse_engineer=True, output_dir=str(tmp_path))
    assert history.history == []


async def test_ctrl_c_at_the_terminal_follow_up_prompt_finishes_the_run(tmp_path, monkeypatch):
    from reverse_api.engines.claude.engineer import ClaudeEngineer

    eng = ClaudeEngineer(run_id="r1", har_path=tmp_path / "recording.har", prompt="p", output_dir=str(tmp_path))
    eng.ui = MagicMock()

    async def cancelled_wait(*_: Any) -> None:
        raise asyncio.CancelledError  # what asyncio.run's SIGINT handler does to the waiting prompt

    monkeypatch.setattr("reverse_api.engines.base.read_line", cancelled_wait)
    assert await eng._prompt_follow_up() is None


def test_a_stopped_prompt_does_not_keep_the_run_waiting_for_enter(monkeypatch):
    import threading
    import time

    from reverse_api.engines.questions import read_line

    monkeypatch.setattr("builtins.input", lambda prompt="": threading.Event().wait())  # a user who never presses Enter

    async def main() -> None:
        prompt = asyncio.ensure_future(read_line("  > "))
        await asyncio.sleep(0.05)
        prompt.cancel()
        with pytest.raises(asyncio.CancelledError):
            await prompt

    started = time.monotonic()
    runner = threading.Thread(target=asyncio.run, args=(main(),), daemon=True)
    runner.start()
    runner.join(timeout=5)
    assert not runner.is_alive() and time.monotonic() - started < 5


QUOTA = "Free usage exceeded, subscribe to Go"


class TerminalUI:
    def __init__(self) -> None:
        self.shown: list[str] = []
        self.console = MagicMock()

    def error(self, message: str, *, unexpected: bool | None = None) -> None:
        self.shown.append(message)


class RefusedEngine(Engine):
    """An engine whose provider refuses the run: it shows why, then returns no result, as every engine does."""

    def __init__(self, ui: Any = None) -> None:
        super().__init__(failed)
        self.ui = ui if ui is not None else TerminalUI()

    async def analyze_and_generate(self) -> None:
        self.ui.error("first try failed")
        self.ui.error(QUOTA, unexpected=False)
        return None


def test_a_run_without_a_result_keeps_what_its_engine_said_and_leaves_its_ui_as_it_was():
    engine = RefusedEngine()
    outcome = run_engine(engine)  # type: ignore[arg-type]
    assert outcome == RunOutcome(None, failure=QUOTA)
    assert outcome.failed() == {"error": QUOTA, "error_kind": "engine_failure", "error_reported": True, "usage": {}}
    assert engine.ui.shown == ["first try failed", QUOTA]
    assert "error" not in vars(engine.ui)


def test_an_error_shown_by_a_run_that_still_finished_is_not_its_failure():
    async def recovered() -> dict[str, Any]:
        engine.ui.error("a retry was needed")
        return PARTIAL

    engine = Engine(recovered)
    outcome = run_engine(engine)  # type: ignore[arg-type]
    assert outcome.result == PARTIAL and outcome.failed() is None
    engine.ui.error.assert_called_once_with("a retry was needed")


def test_an_agent_json_run_refused_by_its_provider_says_why(tmp_path, monkeypatch):
    import json

    from click.testing import CliRunner

    from reverse_api.cli import commands as cli
    from reverse_api.config import ConfigManager
    from reverse_api.runs.session import SessionManager

    config = ConfigManager(tmp_path / "config.json")
    config.config.update({"sdk": "claude", "real_time_sync": False, "agent_provider": "auto", "output_dir": str(tmp_path)})
    monkeypatch.setattr(context, "config_manager", config)
    monkeypatch.setattr(context, "session_manager", SessionManager(tmp_path / "history.json"))
    monkeypatch.setattr("reverse_api.engines.claude.agent.ClaudeAutoEngineer", lambda **_: RefusedEngine())

    result = CliRunner().invoke(cli.main, ["agent", "-p", "the jobs api", "--json", "--headless"])

    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert result.exit_code == 1, result.output
    assert (payload["status"], payload["error"], payload["error_kind"]) == ("error", QUOTA, "engine_failure")


@pytest.mark.parametrize("flags", [["--json"], []])
def test_an_engineer_run_refused_by_its_provider_says_why_and_fails(tmp_path, monkeypatch, flags):
    import json

    from click.testing import CliRunner

    from reverse_api.cli import commands as cli

    engineer_setup(tmp_path, monkeypatch, "done")
    engine = RefusedEngine()
    monkeypatch.setattr("reverse_api.engines.claude.engineer.ClaudeEngineer", lambda **_: engine)

    result = CliRunner().invoke(cli.main, ["engineer", "run1", "--no-interactive", *flags])

    assert result.exit_code == 1, result.output
    if flags:
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        assert (payload["error"], payload["error_kind"]) == (QUOTA, "engine_failure")
    assert engine.ui.shown[-1] == QUOTA


def test_a_failure_shown_with_rich_markup_is_reported_as_text():
    class MarkedUp(RefusedEngine):
        async def analyze_and_generate(self) -> None:
            self.ui.error("[red]OpenCode refused[/red] the session: [bold]quota[/bold]")
            return None

    assert run_engine(MarkedUp()).failure == "OpenCode refused the session: quota"  # type: ignore[arg-type]


@pytest.mark.parametrize("command", ["engineer", "agent"])
def test_a_run_that_writes_no_client_fails_in_the_terminal_as_in_json(tmp_path, monkeypatch, command):
    from click.testing import CliRunner

    from reverse_api.cli import commands as cli  # auto_engineer first: its classes derive from the engine replaced below
    from reverse_api.engines.claude import agent as auto_engineer

    engineer_setup(tmp_path, monkeypatch, "done")
    context.config_manager.config["agent_provider"] = "auto"
    missing = tmp_path / "scripts" / "run1" / "nothing_here.py"

    async def finished_without_a_client() -> dict[str, Any]:
        return {"script_path": str(missing), "usage": {}}

    engine = Engine(finished_without_a_client)
    monkeypatch.setattr("reverse_api.engines.claude.engineer.ClaudeEngineer", lambda **_: engine)
    monkeypatch.setattr(auto_engineer, "ClaudeAutoEngineer", lambda **_: engine)
    args = ["engineer", "run1"] if command == "engineer" else ["agent", "-p", "the jobs api", "--headless"]

    result = CliRunner().invoke(cli.main, [*args, "--no-interactive"])

    assert result.exit_code == 1, result.output
    assert f"without writing a client at {missing}" in result.output.replace("\n", "")  # the terminal wraps it
    # Nothing announced or copied; the path stays recorded, so `run --ls` still finds what the agent wrote there.
    assert "decoding complete" not in result.output
    assert sorted(p.name for p in (tmp_path / "scripts").iterdir()) == ["run1"]
    if command == "engineer":
        assert context.session_manager.get_run("run1")["paths"]["script_path"] == str(missing)


def test_a_json_stream_error_event_carries_text_not_markup():
    from reverse_api.output.stream import StreamingUIWrapper

    events: list[dict[str, Any]] = []
    StreamingUIWrapper(MagicMock(), events.append).error("[bold red]OpenCode refused[/bold red] the session")
    assert events == [{"event": "error", "message": "OpenCode refused the session"}]


def test_dry_run_checks_the_data_directory_rae_home_names(app_dir):
    import json

    from click.testing import CliRunner

    from reverse_api.cli import commands as cli

    result = CliRunner().invoke(cli.main, ["agent", "-p", "the jobs api", "--dry-run", "--headless"])
    output_dir = next(c for c in json.loads(result.stdout)["checks"] if c["name"] == "output_dir")
    assert output_dir["message"] == str(app_dir / "runs")


def test_a_re_engineer_that_writes_no_client_keeps_the_one_that_works(tmp_path, monkeypatch):

    history, partial = engineer_setup(tmp_path, monkeypatch, "done")
    history.update_run(run_id="run1", paths={"script_path": partial["script_path"]})  # the client a first run wrote

    async def wrote_another_file() -> dict[str, Any]:
        return {"script_path": str(tmp_path / "other" / "api_client.py"), "usage": {}}

    monkeypatch.setattr("reverse_api.engines.claude.engineer.ClaudeEngineer", lambda **_: Engine(wrote_another_file))
    result = cli_runs.run_engineer("run1", output_dir=str(tmp_path / "other"), interactive=False)

    assert result is not None and result["error_kind"] == "engine_failure"
    assert history.get_run("run1")["paths"]["script_path"] == partial["script_path"]
