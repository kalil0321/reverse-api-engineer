"""Case-insensitive matching of saved prompts, models and script folders."""

import json
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from reverse_api.cli import main
from reverse_api.runs import context


@pytest.mark.parametrize(("saved", "query"), [("Straße", "STRASSE"), ("ΟΣ", "οσ"), ("Oslo", "OSLO"), ("第一列", "第一")])
def test_history_matches_caseless_prompts(tmp_path, monkeypatch, saved, query):
    monkeypatch.chdir(tmp_path)
    script = tmp_path / "scripts" / "abc123" / "api_client.py"
    script.parent.mkdir(parents=True)
    script.write_text("raise AssertionError('must not execute')", encoding="utf-8")
    context.session_manager.add_run("abc123", saved, paths={"script_path": str(script)})
    context.session_manager.add_run("def456", "unrelated")
    runner = CliRunner()
    listed = runner.invoke(main, ["list", "--json", "--search", query])
    with patch("subprocess.run") as run:
        discovered = runner.invoke(main, ["run", query, "--ls", "--json"])
    run.assert_not_called()
    assert listed.exit_code == 0, listed.output
    assert [(r["run_id"], r["prompt"]) for r in json.loads(listed.stdout)] == [("abc123", saved)]
    assert discovered.exit_code == 0, discovered.output
    assert json.loads(discovered.stdout)["run_id"] == "abc123"


def test_history_matches_caseless_model_names(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    context.session_manager.add_run("abc123", "first", model="Straße-model")
    context.session_manager.add_run("def456", "second", model="different-model")
    listed = CliRunner().invoke(main, ["list", "--json", "--model", "STRASSE"])
    assert listed.exit_code == 0, listed.output
    assert [r["run_id"] for r in json.loads(listed.stdout)] == ["abc123"]


def test_history_matches_caseless_script_folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    script = tmp_path / "Straße" / "api_client.py"
    script.parent.mkdir()
    script.write_text("raise AssertionError('must not execute')", encoding="utf-8")
    context.session_manager.add_run("abc123", "unrelated prompt", paths={"script_path": str(script)})
    runner = CliRunner()
    discovered = runner.invoke(main, ["run", "STRASSE", "--ls", "--json"])
    assert discovered.exit_code == 0, discovered.output
    assert json.loads(discovered.stdout)["run_id"] == "abc123"


def test_caseless_matches_still_require_an_exact_id_when_ambiguous(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for run_id, prompt in (("abc123", "Straße"), ("def456", "STRASSE")):
        script = tmp_path / run_id / "api_client.py"
        script.parent.mkdir()
        script.write_text("raise AssertionError('must not execute')", encoding="utf-8")
        context.session_manager.add_run(run_id, prompt, paths={"script_path": str(script)})
    runner = CliRunner()
    ambiguous = runner.invoke(main, ["run", "STRASSE", "--ls", "--json"])
    assert ambiguous.exit_code != 0
    assert "Multiple runs match" in ambiguous.stdout
    exact = runner.invoke(main, ["run", "abc123", "--ls", "--json"])
    assert exact.exit_code == 0, exact.output
    assert json.loads(exact.stdout)["run_id"] == "abc123"
