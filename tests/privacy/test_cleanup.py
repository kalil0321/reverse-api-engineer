"""What a run holds of the credentials is gone when it ends, whatever goes wrong on the way out."""

import json
import secrets
import shutil

import pytest

from reverse_api.cli.batch import finished_jobs, outcome_of
from reverse_api.engines.runner import run_engine
from reverse_api.output.payload import _build_agent_payload, _build_engineer_payload
from tests.fake_secrets import fake_secret
from tests.privacy.test_engines import build


def _broken(error):
    def fail(*_, **__):
        raise error

    return fail


@pytest.mark.parametrize("error", [KeyboardInterrupt, OSError("busy")])
@pytest.mark.parametrize("step", ["filler", "ended", "both"])
def test_each_step_runs_whatever_the_others_do(tmp_path, app_dir, error, step):
    def look(eng):
        if step in ("filler", "both"):
            eng.privacy.filler.stop = _broken(error)
        if step in ("ended", "both"):
            eng._run_ended = _broken(error)

    eng = build("claude", tmp_path, look)
    with pytest.raises((KeyboardInterrupt, OSError)):
        run_engine(eng)
    assert not list((app_dir / "vaults").iterdir()) and not eng.work_dir.exists()


def test_a_sync_stops_although_the_env_file_could_not_be_filled(tmp_path):
    stopped = []

    def look(eng):
        eng.privacy.filler.stop = _broken(KeyboardInterrupt)
        eng.sync.stop = lambda: stopped.append(True)

    with pytest.raises(KeyboardInterrupt):
        run_engine(build("claude", tmp_path, look))
    assert stopped


@pytest.mark.parametrize("held", [2, 10_000])
def test_a_folder_that_stays_is_tried_again_then_named(tmp_path, app_dir, monkeypatch, held):
    """Windows removes no file that another program has open."""
    real, tries, said = shutil.rmtree, [], []

    def rmtree(path, *args, **kwargs):
        if app_dir / "vaults" not in type(app_dir)(path).parents:
            return real(path, *args, **kwargs)
        tries.append(path)
        return None if len(tries) <= held else real(path, *args, **kwargs)

    monkeypatch.setattr("reverse_api.privacy.run._PAUSE", 0.001)
    eng = build("claude", tmp_path, lambda eng: None)
    eng.ui.console.print = lambda *text, **_: said.append(" ".join(map(str, text)))
    monkeypatch.setattr(shutil, "rmtree", rmtree)
    run_engine(eng)
    left = list((app_dir / "vaults").iterdir())
    named = [line for line in said if "could not be removed" in line]
    if held == 2:
        assert not left and not named
    else:
        assert left and str(left[0]) in named[0].replace("\n", "")


def test_a_client_left_with_a_stand_in_is_reported(tmp_path):
    def look(eng):
        stand_in = eng.privacy.vault.hide(fake_secret("a7Q"), "sid")
        (eng.scripts_dir / "api_client.py").write_text(f"SID = '{stand_in}'\n")

    warnings = run_engine(build("claude", tmp_path, look)).notes.warnings
    (left,) = [w for w in warnings if w["code"] == "stand_ins_left"]
    assert "api_client.py" in left["message"]


@pytest.mark.parametrize("filename", [".env", "api_client.c", "api_client.py"])
def test_a_client_with_unresolved_credentials_fails_generation(tmp_path, filename):
    async def look(eng):
        lost = "hidden_sid_" + fake_secret("")[:10]
        script = eng.scripts_dir / "api_client.c"
        script.write_text("int main() { return 0; }\n")
        line = f'#define SID "{lost}"' if filename.endswith(".c") else f'SID="{lost}"'
        (eng.scripts_dir / filename).write_text(line + "\n")
        return {"script_path": str(script)}

    outcome = run_engine(build("claude", tmp_path, look))
    assert outcome.result is None and outcome.failed()["error_kind"] == "engine_failure"
    assert "hidden_" not in outcome.failure and filename in outcome.failure
    info = {"run_id": "one", **outcome.notes.fields()}
    agent = _build_agent_payload(info, prompt=None, url=None)
    engineer = _build_engineer_payload(info, run_id="one", prompt=None, fresh=False)
    assert agent["status"] == engineer["status"] == "error"
    assert agent["error_kind"] == engineer["error_kind"] == "engine_failure"
    earlier = {**info, "event": "result", "status": "ok", "input": {}}
    assert outcome_of(earlier)[0] == "error" and not finished_jobs(json.dumps(earlier))


def test_comments_do_not_make_a_client_fail(tmp_path):
    def look(eng):
        lost = "hidden_sid_" + fake_secret("")[:10]
        (eng.scripts_dir / ".env").write_text(f"X=1 # {lost}\n")
        (eng.scripts_dir / "client.py").write_text(f"x = 1  # {lost}\n")
        (eng.scripts_dir / "client.c").write_text(f"/* {lost} */\n// {lost}\n")

    outcome = run_engine(build("claude", tmp_path, look))
    assert outcome.failure is None and all(w["code"] != "stand_ins_left" for w in outcome.notes.warnings)


def test_a_number_known_to_be_a_credential_keeps_the_log_readable(tmp_path):
    number, logs = 10**19 + secrets.randbelow(10**18), []

    def look(eng):
        eng.privacy.vault.hide(str(number), "sid")
        eng.message_store.save_tool_result("Bash", False, {"id": number})
        logs.append(eng.message_store.messages_path.read_text().splitlines())

    run_engine(build("claude", tmp_path, look))
    said = [json.loads(line) for line in logs[0]]
    assert str(number) not in json.dumps(said) and "hidden_" in json.dumps(said)


def test_nothing_changes_the_client_after_the_last_sync(tmp_path, monkeypatch):
    """A file another program held until then would leave the project's copy behind."""
    from reverse_api.privacy import vault as module

    order, real = [], module.replace_text

    def held(*given):
        if "synced" not in order:
            raise PermissionError(13, "in use")
        return real(*given)

    def look(eng):
        monkeypatch.setattr(module, "replace_text", held)
        eng.sync.stop = lambda: order.append("synced")
        (eng.scripts_dir / ".env").write_text(f"SID={eng.privacy.vault.hide(fake_secret('a7Q'), 'sid')}\n")

    eng = build("claude", tmp_path, look)
    warnings = run_engine(eng).notes.warnings
    assert order == ["synced"] and "hidden_sid_" in (eng.scripts_dir / ".env").read_text()
    assert "stand_ins_left" in [warning["code"] for warning in warnings]


def test_a_value_some_readers_change_is_reported(tmp_path):
    def look(eng):
        value = fake_secret("a7Q") + "${HOME}"
        (eng.scripts_dir / ".env").write_text(f"SID={eng.privacy.vault.hide(value, 'sid')}\n")

    codes = {w["code"]: w["message"] for w in run_engine(build("claude", tmp_path, look)).notes.warnings}
    assert "interpolate=False" in codes["credential_misread"] and "stand_ins_left" not in codes


@pytest.mark.parametrize("held", [2, 10_000])
@pytest.mark.parametrize("error", [KeyboardInterrupt, OSError("full")])
def test_a_vault_that_cannot_be_set_up_is_removed_or_named(tmp_path, app_dir, monkeypatch, capsys, held, error):
    from reverse_api.privacy.run import RunPrivacy

    real, tries = shutil.rmtree, []

    def rmtree(path, *args, **kwargs):
        tries.append(path)
        return None if len(tries) <= held else real(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    monkeypatch.setattr("reverse_api.privacy.run._PAUSE", 0.001)
    monkeypatch.setattr("reverse_api.privacy.vault.Vault.refresh", _broken(error))
    with pytest.raises(type(error) if isinstance(error, Exception) else error):
        RunPrivacy(tmp_path, tmp_path / "work", tmp_path / "recording.har")
    left, said = list((app_dir / "vaults").iterdir()), capsys.readouterr().err
    assert (not left and not said) if held == 2 else (str(left[0]) in said)
