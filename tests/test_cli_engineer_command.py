"""Tests for the `engineer` click command wiring.

Specifically: --prompt and --fresh must combine the way the old `@id <run_id>
[--fresh] <prompt>` REPL syntax did. Without --fresh, --prompt is layered as
*additional instructions* so the captured run's original goal is preserved;
with --fresh, --prompt fully replaces the original goal.

Regression for chatgpt-codex-connector PR #63 review (P2).
"""

from unittest.mock import patch

import pytest
from click.testing import CliRunner

from reverse_api.cli import engineer


class TestEngineerCommandPromptWiring:
    """`engineer <run_id> [--prompt] [--fresh]` flag combinations."""

    def test_no_prompt_no_fresh(self):
        runner = CliRunner()
        with patch("reverse_api.cli.run_engineer") as mock_run:
            result = runner.invoke(engineer, ["abc123"])
        assert result.exit_code == 0, result.output
        kwargs = mock_run.call_args.kwargs
        assert kwargs["prompt"] is None
        assert kwargs["additional_instructions"] is None
        assert kwargs["is_fresh"] is False

    def test_prompt_without_fresh_is_additive(self):
        """Without --fresh, --prompt becomes additional_instructions so the
        run's original prompt is still loaded by run_engineer.
        """
        runner = CliRunner()
        with patch("reverse_api.cli.run_engineer") as mock_run:
            result = runner.invoke(engineer, ["abc123", "--prompt", "add pagination"])
        assert result.exit_code == 0, result.output
        kwargs = mock_run.call_args.kwargs
        assert kwargs["prompt"] is None, "must NOT pass user text as the main prompt without --fresh"
        assert kwargs["additional_instructions"] == "add pagination"
        assert kwargs["is_fresh"] is False

    def test_fresh_without_prompt(self):
        runner = CliRunner()
        with patch("reverse_api.cli.run_engineer") as mock_run:
            result = runner.invoke(engineer, ["abc123", "--fresh"])
        assert result.exit_code == 0, result.output
        kwargs = mock_run.call_args.kwargs
        assert kwargs["prompt"] is None
        assert kwargs["additional_instructions"] is None
        assert kwargs["is_fresh"] is True

    def test_fresh_with_prompt_replaces_main(self):
        """With --fresh, --prompt fully replaces the run's original goal."""
        runner = CliRunner()
        with patch("reverse_api.cli.run_engineer") as mock_run:
            result = runner.invoke(
                engineer, ["abc123", "--fresh", "--prompt", "reverse engineer the auth flow only"]
            )
        assert result.exit_code == 0, result.output
        kwargs = mock_run.call_args.kwargs
        assert kwargs["prompt"] == "reverse engineer the auth flow only"
        assert kwargs["additional_instructions"] is None
        assert kwargs["is_fresh"] is True


@pytest.mark.parametrize(
    ("result", "code"),
    [
        (None, 1),  # run not found, or the engine failed
        ({"error": "interrupted"}, 1),
        ({"error": "no HAR", "error_kind": "misuse"}, 2),
        ({"script_path": __file__}, 0),  # the client exists
        ({"script_path": "never_written.py"}, 1),
    ],
)
def test_a_failed_run_exits_non_zero_without_json(result, code):
    with patch("reverse_api.cli.run_engineer", return_value=result):
        assert CliRunner().invoke(engineer, ["abc123", "--no-interactive"]).exit_code == code
