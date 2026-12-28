"""Case-insensitive matching of saved prompts, models and script folders."""

import json
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from reverse_api.cli import main
from reverse_api.runs import context


@pytest.mark.parametrize(
    ("saved", "query"), [("Straße", "STRASSE"), ("ΟΣ", "οσ"), ("Oslo", "OSLO"), ("第一列", "第一"), ("cafe\u0301", "CAFÉ"), ("CAFÉ", "cafe\u0301")]
)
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


@pytest.mark.parametrize(("saved", "query"), [("Straße-model", "STRASSE"), ("cafe\u0301-model", "CAFÉ"), ("CAFÉ-model", "cafe\u0301")])
def test_history_matches_caseless_model_names(tmp_path, monkeypatch, saved, query):
    monkeypatch.chdir(tmp_path)
    context.session_manager.add_run("abc123", "first", model=saved)
    context.session_manager.add_run("def456", "second", model="different-model")
    listed = CliRunner().invoke(main, ["list", "--json", "--model", query])
    assert listed.exit_code == 0, listed.output
    assert [(r["run_id"], r["model"]) for r in json.loads(listed.stdout)] == [("abc123", saved)]


@pytest.mark.parametrize(("saved", "query"), [("Straße", "STRASSE"), ("cafe\u0301", "CAFÉ"), ("CAFÉ", "cafe\u0301")])
def test_history_matches_caseless_script_folder(tmp_path, monkeypatch, saved, query):
    monkeypatch.chdir(tmp_path)
    script = tmp_path / saved / "api_client.py"
    script.parent.mkdir()
    script.write_text("raise AssertionError('must not execute')", encoding="utf-8")
    context.session_manager.add_run("abc123", "unrelated prompt", paths={"script_path": str(script)})
    runner = CliRunner()
    discovered = runner.invoke(main, ["run", query, "--ls", "--json"])
    assert discovered.exit_code == 0, discovered.output
    assert json.loads(discovered.stdout)["run_id"] == "abc123"


@pytest.mark.parametrize(("first", "second", "query"), [("Straße", "STRASSE", "STRASSE"), ("cafe\u0301", "CAFÉ", "CAFÉ")])
def test_caseless_matches_still_require_an_exact_id_when_ambiguous(tmp_path, monkeypatch, first, second, query):
    monkeypatch.chdir(tmp_path)
    for run_id, prompt in (("abc123", first), ("def456", second)):
        script = tmp_path / run_id / "api_client.py"
        script.parent.mkdir()
        script.write_text("raise AssertionError('must not execute')", encoding="utf-8")
        context.session_manager.add_run(run_id, prompt, paths={"script_path": str(script)})
    runner = CliRunner()
    ambiguous = runner.invoke(main, ["run", query, "--ls", "--json"])
    assert ambiguous.exit_code != 0
    assert "Multiple runs match" in ambiguous.stdout
    exact = runner.invoke(main, ["run", "abc123", "--ls", "--json"])
    assert exact.exit_code == 0, exact.output
    assert json.loads(exact.stdout)["run_id"] == "abc123"


@pytest.mark.parametrize(("saved", "query"), [("café", "cafe"), ("Ｚ", "Z")])
def test_history_does_not_remove_accents_or_fold_compatibility_forms(tmp_path, monkeypatch, saved, query):
    monkeypatch.chdir(tmp_path)
    context.session_manager.add_run("abc123", saved, model=saved)
    runner = CliRunner()
    for option in ("--search", "--model"):
        result = runner.invoke(main, ["list", "--json", option, query])
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == []
    result = runner.invoke(main, ["run", query, "--ls", "--json"])
    assert result.exit_code != 0
    assert "No run matching" in result.output
