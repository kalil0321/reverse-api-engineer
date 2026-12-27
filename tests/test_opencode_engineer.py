"""Tests for engines/opencode/engineer.py - OpenCodeEngineer and helpers."""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx2 as httpx
import pytest

from reverse_api.engines.opencode.engineer import OpenCodeEngineer, run_opencode_engineering
from reverse_api.engines.opencode.events import debug_log, format_error
from tests.fake_secrets import fake_secret

SECRET, OTHER = fake_secret(), fake_secret()


class TestDebugLog:
    """Test debug_log function."""

    def test_debug_disabled(self, capsys):
        """No output when DEBUG is disabled."""
        with patch("reverse_api.engines.opencode.events.DEBUG", False):
            debug_log("test message")
            captured = capsys.readouterr()
            assert captured.out == ""

    def test_debug_enabled(self, capsys):
        """Output when DEBUG is enabled."""
        with patch("reverse_api.engines.opencode.events.DEBUG", True):
            debug_log("test message")
            captured = capsys.readouterr()
            assert "test message" in captured.out
            assert "[DEBUG]" in captured.out


class TestFormatError:
    """Test format_error function."""

    def test_basic_exception(self):
        """Formats basic exception."""
        e = Exception("something went wrong")
        result = format_error(e)
        assert "Exception" in result
        assert "something went wrong" in result

    def test_empty_message(self):
        """Formats exception with empty message."""
        e = Exception()
        result = format_error(e)
        assert "no message" in result

    def test_http_status_error(self):
        """Formats HTTP status error."""
        response = MagicMock()
        response.status_code = 500
        response.reason_phrase = "Internal Server Error"
        response.json.return_value = {"error": "server error"}
        e = httpx.HTTPStatusError("error", request=MagicMock(), response=response)
        result = format_error(e)
        assert "500" in result

    def test_http_status_error_non_json(self):
        """Formats HTTP error with non-JSON response."""
        response = MagicMock()
        response.status_code = 500
        response.reason_phrase = "Error"
        response.json.side_effect = ValueError("not json")
        response.text = "plain text error"
        e = httpx.HTTPStatusError("error", request=MagicMock(), response=response)
        result = format_error(e)
        assert "500" in result

    def test_http_status_error_empty_response_text(self):
        """Formats HTTP error with empty response text."""
        response = MagicMock()
        response.status_code = 500
        response.reason_phrase = "Error"
        response.json.side_effect = ValueError("not json")
        response.text = ""
        e = httpx.HTTPStatusError("error", request=MagicMock(), response=response)
        result = format_error(e)
        assert "500" in result

    def test_connect_error(self):
        """Formats connect error."""
        e = httpx.ConnectError("Connection refused")
        result = format_error(e)
        assert "ConnectError" in result

    def test_read_error(self):
        """Formats read error."""
        e = httpx.ReadError("Connection reset")
        result = format_error(e)
        assert "ReadError" in result

    def test_timeout_error(self):
        """Formats timeout error."""
        e = httpx.TimeoutException("Request timed out")
        result = format_error(e)
        assert "TimeoutException" in result

    def test_debug_mode_includes_traceback(self):
        """Debug mode includes traceback."""
        with patch("reverse_api.engines.opencode.events.DEBUG", True):
            try:
                raise ValueError("test error")
            except ValueError as e:
                result = format_error(e)
                assert "Traceback" in result

    def test_http_error_with_json_body(self):
        """HTTP error with JSON body shows response content."""
        response = MagicMock()
        response.status_code = 422
        response.reason_phrase = "Unprocessable Entity"
        response.json.return_value = {"detail": "Validation error", "field": "name"}
        e = httpx.HTTPStatusError("error", request=MagicMock(), response=response)
        result = format_error(e)
        assert "422" in result
        assert "Unprocessable Entity" in result

    def test_connect_error_with_connection_refused(self):
        """Connect error with 'Connection refused' in message."""
        e = httpx.ConnectError("Connection refused")
        result = format_error(e)
        assert "Unable to connect" in result

    def test_connect_error_with_other_message(self):
        """Connect error with non-refused message shows details."""
        e = httpx.ConnectError("DNS resolution failed")
        result = format_error(e)
        assert "DNS resolution failed" in result

    def test_http_status_error_response_access_fails(self):
        """HTTP status error where response access raises."""
        response = MagicMock()
        type(response).status_code = property(lambda self: (_ for _ in ()).throw(RuntimeError("oops")))
        e = httpx.HTTPStatusError("error", request=MagicMock(), response=response)
        result = format_error(e)
        assert "HTTPStatusError" in result


class TestOpenCodeEngineerModelMap:
    """Test OpenCodeEngineer MODEL_MAP."""

    def test_model_map(self):
        """MODEL_MAP has expected entries."""
        assert OpenCodeEngineer.MODEL_MAP["sonnet"] == "claude-sonnet-4-6"
        assert OpenCodeEngineer.MODEL_MAP["opus"] == "claude-opus-4-6"
        assert OpenCodeEngineer.MODEL_MAP["haiku"] == "claude-haiku-4-5"


class TestOpenCodeEngineerInit:
    """Test OpenCodeEngineer initialization."""

    def test_init(self, tmp_path):
        """Initializes with OpenCode-specific attributes."""
        har_path = tmp_path / "test.har"
        har_path.touch()

        with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"):
            with patch("reverse_api.engines.base.MessageStore"):
                with patch("reverse_api.engines.opencode.engineer.OpenCodeUI"):
                    eng = OpenCodeEngineer(
                        run_id="test123",
                        har_path=har_path,
                        prompt="test prompt",
                        output_dir=str(tmp_path),
                        opencode_provider="anthropic",
                        opencode_model="claude-opus-4-6",
                    )
                    assert eng.opencode_provider == "anthropic"
                    assert eng.opencode_model == "claude-opus-4-6"
                    assert eng._session_id is None

    def test_init_default_opencode_kwargs(self, tmp_path):
        """Default OpenCode kwargs."""
        har_path = tmp_path / "test.har"
        har_path.touch()

        with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"):
            with patch("reverse_api.engines.base.MessageStore"):
                with patch("reverse_api.engines.opencode.engineer.OpenCodeUI"):
                    eng = OpenCodeEngineer(
                        run_id="test123",
                        har_path=har_path,
                        prompt="test prompt",
                        output_dir=str(tmp_path),
                    )
                    assert eng.opencode_provider == "opencode"
                    assert eng.opencode_model == "big-pickle"


class TestRunOpenCodeEngineering:
    """Test run_opencode_engineering dispatch function."""

    def test_dispatches_to_opencode(self, tmp_path):
        """Creates OpenCodeEngineer and runs async."""
        har_path = tmp_path / "test.har"
        har_path.touch()

        with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"):
            with patch("reverse_api.engines.base.MessageStore"):
                with patch("reverse_api.engines.opencode.engineer.OpenCodeUI"):
                    with patch("reverse_api.engines.opencode.engineer.asyncio.run", return_value={"test": True}) as mock_run:
                        result = run_opencode_engineering(
                            run_id="test123",
                            har_path=har_path,
                            prompt="test prompt",
                        )
                        mock_run.assert_called_once()
                        mock_run.call_args.args[0].close()
                        assert result == {"test": True}


@pytest.mark.asyncio
async def test_a_remote_server_failure_says_why_without_the_auto_start_hint(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    from reverse_api.engines.opencode.engineer import OpenCodeEngineer

    monkeypatch.setenv("OPENCODE_BASE_URL", "https://opencode.example.com")
    eng = OpenCodeEngineer(run_id="r1", har_path=tmp_path / "recording.har", prompt="p", output_dir=str(tmp_path))
    eng.opencode_ui = MagicMock()
    monkeypatch.setattr("reverse_api.engines.opencode.engineer.ensure_opencode_server", AsyncMock(side_effect=KeyError("providers")))

    assert await eng._prepare_server(AsyncMock()) is False

    message = eng.opencode_ui.error.call_args.args[0]
    assert message.startswith("OpenCode at https://opencode.example.com could not be used:") and "providers" in message
    printed = " ".join(str(call.args[0]) for call in eng.opencode_ui.console.print.call_args_list)
    assert "auto-start" not in printed



def test_an_http_error_is_formatted_without_its_credentials_whatever_its_body():
    from reverse_api.engines.opencode.events import format_error

    password = f"{SECRET}'{OTHER}"  # an apostrophe, which httpx leaves as it is
    request = httpx.Request("GET", f"https://opencode:{password}@server.example/api/session?location=%2Fw")
    response = httpx.Response(502, text="bad gateway from https://upstream.example", request=request)
    message = f"Server error '502 Bad Gateway' for url 'https://opencode:{password}@server.example/api/session?location=%2Fw'"
    error = httpx.HTTPStatusError(message, request=request, response=response)

    shown = format_error(error)

    assert SECRET not in shown and OTHER not in shown and "location=" not in shown and "upstream.example" in shown



def test_a_reason_phrase_carrying_a_url_is_shown_without_its_credentials():
    from reverse_api.engines.opencode.events import format_error

    request = httpx.Request("GET", "https://host.test/api/session/ses_1")
    response = httpx.Response(502, request=request, extensions={"reason_phrase": f"Bad upstream https://me:{SECRET}@host.test/path".encode()})
    shown = format_error(httpx.HTTPStatusError("Server error '502'", request=request, response=response))

    assert SECRET not in shown and "https://host.test/path" in shown
