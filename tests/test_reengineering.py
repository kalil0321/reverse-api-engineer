"""Engineering a saved capture again, with the engine's turn supplied by the test."""

import asyncio
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from reverse_api.cli import commands as cli
from reverse_api.engines.claude.engineer import ClaudeEngineer
from reverse_api.runs import capture, context, engineering
from reverse_api.runs.clients import discover_scripts
from reverse_api.runs.session import SessionManager
from tests.fake_secrets import fake_secret


@pytest.fixture
def recorded(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    context.config_manager.config.update(sdk="claude", real_time_sync=False, output_dir=str(tmp_path / "setting"))
    root = tmp_path / "private"
    har = root / "har" / "r1"
    har.mkdir(parents=True)
    (har / "recording.har").write_text("{}")
    client = root / "scripts" / "r1" / "api_client.py"
    client.parent.mkdir(parents=True)
    client.write_text("print('working')")
    context.session_manager.add_run("r1", "jobs", paths={"har_dir": str(har), "script_path": str(client)}, usage={"input_tokens": 7})
    return client


@pytest.mark.parametrize("end", ["budget", "interrupt", "cancel", "error", "secret"])
def test_a_failed_attempt_keeps_the_working_client_and_adds_its_usage(recorded, tmp_path, monkeypatch, end):
    async def attempt(self):
        path = self.scripts_dir / "api_client.py"
        path.write_text("unfinished")
        self.usage_metadata = {"input_tokens": 3, "estimated_cost_usd": 0.6}
        result = {"script_path": str(path)}
        if end == "budget":
            assert self._over_budget()
            return None
        if end in ("cancel", "interrupt"):
            stop = asyncio.CancelledError() if end == "cancel" else KeyboardInterrupt()
            stop.partial_result = result
            raise stop
        if end == "secret":
            path.write_text('headers = {"Authorization": "Bearer ' + fake_secret() * 2 + '"}')
        else:
            result["error"] = "the turn failed"
        return result

    monkeypatch.setattr(ClaudeEngineer, "analyze_and_generate", attempt)
    other = tmp_path / "other"
    limit = ["--max-cost", "0.5"] if end == "budget" else []
    result = CliRunner().invoke(cli.engineer, ["r1", "-o", str(other), *limit, "--json"])
    payload = json.loads(result.stdout)
    assert result.exit_code == 1 and payload["status"] == "error"
    assert Path(payload["script_path"]) == other / "scripts" / "r1" / "api_client.py"
    saved = SessionManager(context.session_manager.history_path).get_run("r1")
    assert saved["usage"]["input_tokens"] == 10
    assert saved["paths"]["script_path"] == str(recorded)
    assert discover_scripts("r1", str(other), saved) == [recorded]


def test_a_stopped_agent_resume_keeps_the_working_client(recorded, tmp_path, monkeypatch):
    async def stop(self):
        path = self.scripts_dir / "api_client.py"
        path.write_text("unfinished")
        exc = asyncio.CancelledError()
        exc.partial_result = {"script_path": str(path), "usage": {"input_tokens": 3}}
        raise exc

    monkeypatch.setattr(ClaudeEngineer, "analyze_and_generate", stop)
    context.session_manager.update_run("r1", sdk_session={"id": "s", "sdk": "claude", "mode": "agent"})
    resume = context.session_manager.get_run("r1")
    result = capture.run_auto_capture(prompt="jobs", output_dir=str(tmp_path / "other"), agent_provider="auto", resume=resume)
    assert result["error"] and result["script_path"] != str(recorded)
    saved = context.session_manager.get_run("r1")
    assert saved["usage"]["input_tokens"] == 10
    assert saved["paths"]["script_path"] == str(recorded)


@pytest.mark.parametrize("flag", ["--json", "--json-stream"])
@pytest.mark.parametrize("sdk", ["claude", "agy"])
def test_a_fresh_run_must_rewrite_the_client_and_says_why_it_did_not(recorded, tmp_path, monkeypatch, flag, sdk):
    context.config_manager.config["sdk"] = sdk
    other = tmp_path / "other"
    stale = other / "scripts" / "r1" / "api_client.py"
    stale.parent.mkdir(parents=True)
    stale.write_text("earlier")
    reason = "A login is required."

    async def blocked(self, *args):
        self._report_path.write_text(json.dumps({"outcome": "blocked", "reason": reason}))
        self.usage_metadata["input_tokens"] = 3
        return {"script_path": str(stale)}

    monkeypatch.setattr(ClaudeEngineer, "analyze_and_generate", blocked)
    monkeypatch.setattr("reverse_api.engines.agy.program.agy_binary", lambda: "agy")
    monkeypatch.setattr("reverse_api.engines.agy.engineer.AgyEngineer._one_turn", blocked)
    result = CliRunner().invoke(cli.engineer, ["r1", "-o", str(other), "--fresh", flag])
    payload = json.loads(result.stdout.splitlines()[-1])
    assert result.exit_code == 1, result.output
    assert payload["status"] == "error" and payload["error_kind"] == "engine_failure"
    assert reason in payload["error"] and payload["report"]["outcome"] == "blocked"
    assert payload["usage"]["input_tokens"] == 3
    assert stale.read_text() == "earlier" and context.session_manager.get_run("r1")["paths"]["script_path"] == str(recorded)


@pytest.mark.parametrize("fresh", [True, False])
def test_a_rewrite_or_an_ordinary_edit_can_use_the_existing_path(recorded, monkeypatch, fresh):
    async def edit(self):
        path = self.scripts_dir / "api_client.py"
        if fresh:
            path.write_text("updated")
        return {"script_path": str(path)}

    monkeypatch.setattr(ClaudeEngineer, "analyze_and_generate", edit)
    args = ["r1", "--json"]
    if fresh:
        args.append("--fresh")
    result = CliRunner().invoke(cli.engineer, args)
    assert result.exit_code == 0 and json.loads(result.stdout)["script_path"] == str(recorded)


def test_an_agent_resume_uses_the_recorded_root_without_project_sync(recorded, monkeypatch):
    async def edit(self):
        assert self.scripts_dir == recorded.parent and not self.enable_sync
        return {"script_path": str(recorded)}

    monkeypatch.setattr(ClaudeEngineer, "analyze_and_generate", edit)
    monkeypatch.setattr("reverse_api.engines.syncing.ClientSync.start", lambda self: None)
    context.config_manager.config["real_time_sync"] = True
    context.session_manager.update_run("r1", sdk_session={"id": "s", "sdk": "claude", "mode": "agent"})
    result = capture.run_auto_capture(prompt="jobs", agent_provider="auto", resume=context.session_manager.get_run("r1"))
    assert not result.get("error"), result


@pytest.mark.parametrize("sync", [True, False])
@pytest.mark.parametrize("fresh", [True, False])
def test_reengineering_uses_the_recorded_root_without_copying_private_files(recorded, monkeypatch, sync, fresh):
    context.config_manager.config["real_time_sync"] = sync
    (recorded.parent / ".env").write_text(fake_secret())
    monkeypatch.setattr(engineering, "generate_folder_name", lambda *args, **kwargs: "jobs")
    monkeypatch.setattr("reverse_api.engines.syncing.ClientSync.start", lambda self: None)

    async def edit(self):
        assert not self.enable_sync
        client = self.scripts_dir / "api_client.py"
        client.write_text("updated")
        self._record_session("new")
        return {"script_path": str(client)}

    monkeypatch.setattr(ClaudeEngineer, "analyze_and_generate", edit)
    result = CliRunner().invoke(cli.engineer, ["r1", "--no-interactive", *(["--fresh"] if fresh else [])])
    assert result.exit_code == 0, result.output
    assert recorded.read_text() == "updated"
    assert context.session_manager.get_run("r1")["sdk_session"]["output_dir"] == str(recorded.parents[2])
    assert not Path("scripts").exists()


@pytest.mark.parametrize("source", ["setting", "session", "explicit", "imported", "legacy"])
def test_engineer_and_dry_run_agree_on_the_output_root(recorded, tmp_path, monkeypatch, source):
    root = tmp_path / source
    args = ["r1"]
    if source in ("imported", "legacy"):
        root = tmp_path / "setting"
        har = tmp_path / "imported" if source == "imported" else root / "har" / "r1"
        har.mkdir(parents=True)
        (har / "recording.har").write_text("{}")
        context.session_manager.add_run("r1", "jobs", paths={"har_dir": str(har)} if source == "imported" else {})
        assert engineering.latest_capture()["run_id"] == "r1"
    elif source == "setting":
        args = ["loose"]
        har = root / "har" / "loose"
        har.mkdir(parents=True)
        (har / "recording.har").write_text("{}")
    else:
        context.session_manager.update_run("r1", sdk_session={"id": "s", "output_dir": str(tmp_path / "session")})
        if source == "explicit":
            args.extend(["-o", str(root)])

    async def write(self):
        assert self.har_path.is_file()
        path = self.scripts_dir / "api_client.py"
        path.write_text("updated")
        return {"script_path": str(path)}

    monkeypatch.setattr(ClaudeEngineer, "analyze_and_generate", write)
    result = CliRunner().invoke(cli.engineer, [*args, "--json"])
    assert result.exit_code == 0, result.output
    assert Path(json.loads(result.stdout)["script_path"]) == root / "scripts" / args[0] / "api_client.py"
    if args[0] == "r1":
        assert context.session_manager.get_run("r1")["paths"]["script_path"] == json.loads(result.stdout)["script_path"]
    dry = CliRunner().invoke(cli.engineer, [*args, "--dry-run"])
    assert dry.exit_code == 0 and json.loads(dry.stdout)["would_run"]["output_dir"] == str(root)


@pytest.mark.parametrize("name", ["../other", "C:/other", r"\\server\share\other"])
def test_a_path_as_a_run_id_never_triggers_a_lookup(name, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("looked up an invalid run")

    monkeypatch.setattr(context.session_manager, "get_run", unexpected)
    monkeypatch.setattr(engineering, "client_language", unexpected)
    for mode in ("--dry-run", "--json"):
        result = CliRunner().invoke(cli.engineer, [name, mode])
        assert result.exit_code == (1 if mode == "--dry-run" else 2)
        assert json.loads(result.stdout)["error_kind"] == "misuse"


def test_an_output_override_keeps_a_legacy_capture(app_dir, tmp_path, monkeypatch):
    har = app_dir / "runs" / "har" / "r1" / "recording.har"
    har.parent.mkdir(parents=True)
    har.write_text("{}")
    context.session_manager.add_run("r1", "jobs")
    assert engineering.latest_capture()["run_id"] == "r1"
    args = ["r1", "-o", str(tmp_path)]
    assert CliRunner().invoke(cli.engineer, [*args, "--dry-run"]).exit_code == 0
    other = tmp_path / "har" / "r1"
    other.mkdir(parents=True)
    (other / "recording.har").write_text("wrong capture")

    async def write(self):
        assert self.har_path == har
        client = self.scripts_dir / "api_client.py"
        client.write_text("1")
        return {"script_path": str(client)}

    monkeypatch.setattr(ClaudeEngineer, "analyze_and_generate", write)
    result = CliRunner().invoke(cli.engineer, [*args, "--json"])
    assert result.exit_code == 0 and Path(json.loads(result.stdout)["script_path"]) == tmp_path / "scripts" / "r1" / "api_client.py"


@pytest.mark.parametrize("isolated", [True, False])
def test_a_loose_capture_cannot_redirect_the_lookup_outside_the_output_folder(tmp_path, monkeypatch, isolated):
    output = tmp_path / "out"
    (output / "har").mkdir(parents=True)
    (tmp_path / "recording.har").write_text("{}")
    try:
        (output / "har" / "r1").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("creating symlinks needs a privilege here")
    monkeypatch.setattr("reverse_api.engines.runner.run_reverse_engineering", lambda **kwargs: pytest.fail("started an engine"))
    monkeypatch.setattr("reverse_api.isolation.engineer._client", lambda *_: pytest.fail("contacted a model"))
    args = ["r1", "-o", str(output), *(["--isolated"] if isolated else [])]
    for mode in ("--dry-run", "--json"):
        result = CliRunner().invoke(cli.engineer, [*args, mode])
        assert result.exit_code == (1 if mode == "--dry-run" else 2)
        assert "Path traversal" in json.loads(result.stdout)["error"]


def test_resuming_checks_the_output_folder_before_looking_for_clients(monkeypatch):
    monkeypatch.setattr(capture, "client_language", lambda *_: pytest.fail("looked inside an invalid folder"))
    resume = {"run_id": "r1", "sdk_session": {"id": "s1", "sdk": "claude", "output_dir": "bad\0path"}}
    result = capture.run_auto_capture(prompt="jobs", agent_provider="auto", headless=True, resume=resume)
    assert result["error_kind"] == "config_invalid" and "output_dir" in result["error"]
