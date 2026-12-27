"""Input checks for isolated engineering with the in-memory Ollama server."""

import json

import pytest

from reverse_api.isolation import engineer as isolated_engineer
from reverse_api.runs import context
from tests.test_isolated_engineer import capture, engineer, home, tree
from tests.test_isolated_engineer import ollama as ollama
from tests.test_isolated_engineer import run as run
from tests.test_traffic import entry


@pytest.mark.parametrize("after_run", [False, True])
def test_isolated_engineering_preserves_unowned_files_in_a_saved_folder(ollama, run, tmp_path, after_run):
    context.config_manager.set("output_dir", str(tmp_path))
    args = (run[0], "--json")
    folder = tmp_path / "scripts" / run[0] / "isolated"
    if after_run:
        assert engineer(*args).exit_code == 0
        folder.rename(tmp_path / "saved")
        ollama.requests.clear()
    folder.mkdir(parents=True)
    (folder / "api_client.py").write_text("mine")
    before = tree(folder.parent)
    result = engineer(*args)
    assert result.exit_code == 1 and json.loads(result.stdout)["error_kind"] == "permission_denied"
    assert tree(folder.parent) == before and ollama.requests == []


def test_an_isolated_run_uses_the_saved_folder_when_history_has_no_path(ollama, tmp_path):
    context.config_manager.set("output_dir", str(tmp_path))
    run_id = capture(tmp_path, [entry("GET", "https://app.example.com/api/a", body='{"a": 1}')], in_history=False)
    context.session_manager.add_run(run_id, "the search api")
    assert engineer(run_id, "--dry-run").exit_code == 0
    assert engineer(run_id, "--json").exit_code == 0
    assert (tmp_path / "scripts" / run_id / "isolated" / "api_client.py").is_file()


@pytest.mark.parametrize("key", ["output_dir", "output_language"])
def test_isolated_engineering_checks_settings_before_contacting_ollama(key, ollama, run, tmp_path):
    file = tmp_path / "file"
    file.touch()
    context.config_manager.set(key, "pyton" if key == "output_language" else str(file))
    for mode in ("--dry-run", "--json"):
        result = engineer(run[0], mode)
        payload = json.loads(result.stdout)
        assert result.exit_code == 1 and payload["error_kind"] == "config_invalid" and key in payload["error"]
    assert not ollama.requests


def test_a_destination_override_does_not_redirect_a_legacy_har(ollama, tmp_path):
    run_id = capture(home() / "runs", [entry("GET", "https://app.example.com/api/a", body='{"a": 1}')], in_history=False)
    context.session_manager.add_run(run_id, "jobs")
    args = [run_id, "-o", str(tmp_path)]
    assert engineer(*args, "--dry-run").exit_code == 0
    other = tmp_path / "har" / run_id
    other.mkdir(parents=True)
    (other / "recording.har").write_text("invalid")
    assert engineer(*args, "--json").exit_code == 0
    assert (tmp_path / "scripts" / run_id / "isolated" / "api_client.py").is_file()


@pytest.mark.parametrize("given", [True, False])
def test_isolation_validates_ids_before_reading_recordings(given, tmp_path, monkeypatch):
    monkeypatch.setattr(context.session_manager, "get_run", lambda _: pytest.fail("invalid lookup"))
    with pytest.raises(isolated_engineer.Refused, match="RUN_ID"):
        isolated_engineer._har("../other", tmp_path / "recording.har" if given else None, None)
