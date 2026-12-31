"""Tests for the chrome-mcp default provider and its auto-connect preflight."""

import json
import socket
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from reverse_api.browser.chrome import CHROME_DEVTOOLS_MCP_PACKAGE, AutoConnectStatus, check_auto_connect
from reverse_api.config import DEFAULT_CONFIG


def _config(tmp_path, provider="chrome-mcp"):
    values = {
        "agent_provider": provider,
        "sdk": "claude",
        "claude_code_model": "claude-sonnet-4-6",
        "output_dir": str(tmp_path),
    }
    return lambda key, default=None: values.get(key, default)


class TestCheckAutoConnect:
    def test_missing_port_file(self, tmp_path):
        status = check_auto_connect(tmp_path)
        assert not status.ok
        assert "chrome://inspect/#remote-debugging" in status.message

    def test_unreadable_port_file(self, tmp_path):
        (tmp_path / "DevToolsActivePort").write_text("not-a-port\n")
        status = check_auto_connect(tmp_path)
        assert not status.ok
        assert "invalid port 'not-a-port'" in status.reason

    def test_empty_port_file(self, tmp_path):
        (tmp_path / "DevToolsActivePort").write_text("")
        status = check_auto_connect(tmp_path)
        assert not status.ok
        assert "the file is empty" in status.reason
        assert "index out of range" not in status.reason

    def test_closed_port(self, tmp_path):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        (tmp_path / "DevToolsActivePort").write_text(f"{port}\n/devtools/browser/x\n")
        status = check_auto_connect(tmp_path, timeout=0.2)
        assert not status.ok
        assert str(port) in status.message

    def test_open_port(self, tmp_path):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            port = server.getsockname()[1]
            (tmp_path / "DevToolsActivePort").write_text(f"{port}\n/devtools/browser/x\n")
            assert check_auto_connect(tmp_path).ok


def test_chrome_devtools_mcp_is_pinned_to_an_exact_release():
    assert CHROME_DEVTOOLS_MCP_PACKAGE == "chrome-devtools-mcp@1.12.0"


def test_chrome_mcp_is_the_default_provider():
    assert DEFAULT_CONFIG["agent_provider"] == "chrome-mcp"


class TestDryRunAutoConnect:
    def _invoke(self, tmp_path, status, *args):
        from reverse_api.cli.agent import agent as agent_cmd

        with patch("reverse_api.runs.context.config_manager") as cm, \
             patch("reverse_api.browser.chrome.check_auto_connect", return_value=status), \
             patch.dict("os.environ", {"ANTHROPIC_API_KEY": "fake"}, clear=False):
            cm.get.side_effect = _config(tmp_path)
            result = CliRunner().invoke(agent_cmd, ["--dry-run", "-p", "fetch jobs", *args])
        return result, json.loads(result.stdout.strip())

    def test_headed_without_auto_connect_is_an_error(self, tmp_path):
        result, payload = self._invoke(tmp_path, AutoConnectStatus(False, "not enabled"))
        assert result.exit_code == 1
        check = next(c for c in payload["checks"] if c["name"] == "chrome-mcp:auto-connect")
        assert check["status"] == "error"
        assert check["message"].startswith("not enabled; ") and "chrome://inspect" in check["message"]
        assert payload["error_kind"] == "config_invalid"

    def test_headed_with_auto_connect_passes(self, tmp_path):
        result, payload = self._invoke(tmp_path, AutoConnectStatus(True, "reachable"))
        check = next(c for c in payload["checks"] if c["name"] == "chrome-mcp:auto-connect")
        assert check["status"] == "ok"

    def test_headless_skips_the_check(self, tmp_path):
        _, payload = self._invoke(tmp_path, AutoConnectStatus(False, "not enabled"), "--headless")
        assert "chrome-mcp:auto-connect" not in {c["name"] for c in payload["checks"]}


def test_agent_json_fails_fast_without_auto_connect(tmp_path):
    from reverse_api.cli.agent import agent as agent_cmd

    with patch("reverse_api.runs.context.config_manager") as cm, \
         patch("reverse_api.browser.chrome.check_auto_connect", return_value=AutoConnectStatus(False, "not enabled")), \
         patch("reverse_api.runs.context.session_manager") as sessions:
        cm.get.side_effect = _config(tmp_path)
        result = CliRunner().invoke(agent_cmd, ["--json", "-p", "fetch jobs", "-u", "https://example.com"])

    payload = json.loads(result.stdout.strip())
    assert result.exit_code == 1
    assert payload["status"] == "error"
    assert payload["error"].startswith("not enabled; ")
    assert payload["error_kind"] == "config_invalid"
    sessions.add_run.assert_not_called()


class TestChromeUserDataDir:
    def test_macos(self, monkeypatch, tmp_path):
        from reverse_api.browser import chrome as chrome_mcp

        monkeypatch.setattr(chrome_mcp.sys, "platform", "darwin")
        monkeypatch.setattr(chrome_mcp.Path, "home", lambda: tmp_path)
        assert chrome_mcp.chrome_user_data_dir() == tmp_path / "Library" / "Application Support" / "Google" / "Chrome"

    def test_windows(self, monkeypatch, tmp_path):
        from reverse_api.browser import chrome as chrome_mcp

        monkeypatch.setattr(chrome_mcp.sys, "platform", "win32")
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        assert chrome_mcp.chrome_user_data_dir() == tmp_path / "Google" / "Chrome" / "User Data"
        monkeypatch.delenv("LOCALAPPDATA")
        assert chrome_mcp.chrome_user_data_dir() is None

    def test_linux(self, monkeypatch, tmp_path):
        from reverse_api.browser import chrome as chrome_mcp

        monkeypatch.setattr(chrome_mcp.sys, "platform", "linux")
        monkeypatch.delenv("CHROME_CONFIG_HOME", raising=False)
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        assert chrome_mcp.chrome_user_data_dir() == tmp_path / "google-chrome"
        monkeypatch.setenv("CHROME_CONFIG_HOME", str(tmp_path / "chrome-home"))
        assert chrome_mcp.chrome_user_data_dir() == tmp_path / "chrome-home" / "google-chrome"


def test_out_of_range_port_is_rejected(tmp_path):
    (tmp_path / "DevToolsActivePort").write_text("999999999999999999999999\n")
    status = check_auto_connect(tmp_path)
    assert not status.ok
    assert "invalid port" in status.reason


def test_unreadable_port_file_is_not_reported_as_disabled(tmp_path):
    (tmp_path / "DevToolsActivePort").mkdir()
    status = check_auto_connect(tmp_path)
    assert not status.ok
    assert "could not read" in status.reason


def test_interactive_run_prints_setup_once(tmp_path, capsys):
    from reverse_api.runs.capture import run_auto_capture

    with patch("reverse_api.runs.context.config_manager") as cm, \
         patch("reverse_api.browser.chrome.check_auto_connect", return_value=AutoConnectStatus(False, "not enabled")), \
         patch("reverse_api.runs.context.session_manager") as sessions:
        cm.get.side_effect = _config(tmp_path)
        result = run_auto_capture(prompt="fetch jobs", url="https://example.com", agent_provider="chrome-mcp")

    out = capsys.readouterr().out
    assert result["error"].startswith("not enabled; ")
    assert result["error_kind"] == "config_invalid" and result["error_reported"] is True
    assert out.count("chrome://inspect/#remote-debugging") == 1
    sessions.add_run.assert_not_called()


class TestEngineerHarlessRuns:
    def _invoke(self, tmp_path, mode, *args):
        from reverse_api.cli.engineer import engineer as engineer_cmd

        run = {"prompt": "fetch jobs", "mode": mode, "paths": {"har_dir": str(tmp_path / "har")}}
        with patch("reverse_api.runs.context.session_manager") as sessions, \
             patch("reverse_api.engines.runner.run_reverse_engineering") as engine:
            sessions.get_run.return_value = run
            result = CliRunner().invoke(engineer_cmd, ["abc123", *args])
        engine.assert_not_called()
        return result

    def test_chrome_mcp_run_is_rejected_as_misuse(self, tmp_path):
        result = self._invoke(tmp_path, "chrome-mcp", "--json")
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        assert result.exit_code == 2
        assert payload["error_kind"] == "misuse"
        assert "captured with chrome-mcp" in payload["error"]

    def test_text_mode_exits_2(self, tmp_path):
        assert self._invoke(tmp_path, "chrome-mcp").exit_code == 2

    def test_other_run_without_har_names_the_path(self, tmp_path):
        result = self._invoke(tmp_path, "auto", "--json")
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        assert payload["error"] == f"run abc123 has no HAR at {tmp_path / 'har' / 'recording.har'}"


def test_engineer_json_runtime_error_mentioning_required_exits_1(tmp_path):
    from reverse_api.cli.engineer import engineer as engineer_cmd

    with patch("reverse_api.cli.runs.run_engineer", return_value={"error": "field X is required by the API"}):
        result = CliRunner().invoke(engineer_cmd, ["abc123", "--json"])
    assert result.exit_code == 1


class TestBrowserUrl:
    """chrome_browser_url: attach to a Chrome running elsewhere (another host, a container)."""

    def test_unset_auto_connects(self, monkeypatch):
        from reverse_api.browser.chrome import chrome_browser_url, chrome_connect_args

        monkeypatch.delenv("RAE_CHROME_BROWSER_URL", raising=False)
        assert chrome_browser_url(lambda key, default=None: None) is None
        assert chrome_connect_args(False, browser_url="") == ["--autoConnect"]

    def test_config_value_is_used(self, monkeypatch):
        from reverse_api.browser.chrome import chrome_browser_url

        monkeypatch.delenv("RAE_CHROME_BROWSER_URL", raising=False)
        get = {"chrome_browser_url": " http://10.0.0.5:9222 "}.get
        assert chrome_browser_url(lambda key, default=None: get(key, default)) == "http://10.0.0.5:9222"

    def test_env_overrides_config(self, monkeypatch):
        from reverse_api.browser.chrome import chrome_browser_url

        monkeypatch.setenv("RAE_CHROME_BROWSER_URL", "http://env:9222")
        assert chrome_browser_url(lambda key, default=None: "http://cfg:9222") == "http://env:9222"

    def test_connect_args(self):
        from reverse_api.browser.chrome import chrome_connect_args

        assert chrome_connect_args(False, browser_url="http://10.0.0.5:9222") == ["--browserUrl", "http://10.0.0.5:9222"]
        assert chrome_connect_args(True, browser_url="http://10.0.0.5:9222") == ["--headless", "--isolated"]

    def test_check_browser_url_unreachable(self):
        from reverse_api.browser.chrome import check_browser_url

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        status = check_browser_url(f"http://127.0.0.1:{port}", timeout=0.5)
        assert not status.ok
        assert f"127.0.0.1:{port}" in status.reason
        assert "chrome_browser_url" in status.message
        assert "auto-connect" not in status.message

    @pytest.mark.parametrize(
        "value,valid",
        [
            ("http://127.0.0.1:9222", True),
            ("127.0.0.1:9222", True),
            ("localhost:9222", True),
            ("chrome:9222", True),
            ("http://[::1]:9222", True),
            ("https://chrome.example.com/devtools", True),
            ("fetch all jobs", False),
            ("Capture this site: https://example.com/ and list the jobs", False),
            ("http://127.0.0.1:9222\nfetch all jobs", False),
            ("ws://127.0.0.1:9222/devtools/browser/x", False),
            ("http://127.0.0.1:99999", False),
            ("http://127.0.0.1:0", False),
            ("http://127.0.0.1:port", False),
            ("http://[::1", False),
            ("http://", False),
        ],
    )
    def test_is_browser_url(self, value, valid):
        from reverse_api.browser.chrome import is_browser_url

        assert is_browser_url(value) is valid

    def test_an_invalid_browser_url_is_refused_without_a_request_or_its_text(self):
        from reverse_api.browser.chrome import check_browser_url

        with patch("reverse_api.browser.chrome.urllib.request.urlopen") as urlopen:
            status = check_browser_url("Capture this site: https://example.com/")
        urlopen.assert_not_called()
        assert not status.ok and "not a DevTools address" in status.reason
        assert "example.com" not in status.message and "chrome_browser_url" in status.message

    def test_a_run_with_an_invalid_browser_url_does_not_print_it(self, monkeypatch, capsys):
        from reverse_api.runs import capture

        monkeypatch.setenv("RAE_CHROME_BROWSER_URL", "Capture this site: https://example.com/")
        _, error = capture._chrome_mcp_preflight()
        assert error is not None and error["error_kind"] == "config_invalid"
        captured = capsys.readouterr()
        assert "example.com" not in captured.out + captured.err + error["error"]

    def test_check_browser_url_reachable(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        from reverse_api.browser.chrome import check_browser_url

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = (
                    json.dumps({"Browser": "Chrome/156.0", "webSocketDebuggerUrl": "ws://h/devtools/browser/x"}).encode()
                    if self.path == "/json/version"
                    else b""
                )
                self.send_response(200 if body else 404)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            status = check_browser_url(f"http://127.0.0.1:{server.server_port}/")
        finally:
            server.shutdown()
        assert status.ok
        assert "Chrome/156.0" in status.reason


class TestDryRunBrowserUrl:
    def _invoke(self, tmp_path, status, *args):
        from reverse_api.cli.agent import agent as agent_cmd

        values = {
            "agent_provider": "chrome-mcp",
            "sdk": "claude",
            "claude_code_model": "claude-sonnet-4-6",
            "output_dir": str(tmp_path),
            "chrome_browser_url": "http://10.0.0.5:9222",
        }
        with patch("reverse_api.runs.context.config_manager") as cm, \
             patch("reverse_api.browser.chrome.check_browser_url", return_value=status) as probe, \
             patch("reverse_api.browser.chrome.check_auto_connect") as auto, \
             patch.dict("os.environ", {"ANTHROPIC_API_KEY": "fake"}, clear=False):
            cm.get.side_effect = lambda key, default=None: values.get(key, default)
            result = CliRunner().invoke(agent_cmd, ["--dry-run", "-p", "fetch jobs", *args])
        return result, json.loads(result.stdout.strip()), probe, auto

    def test_browser_url_replaces_auto_connect(self, tmp_path, monkeypatch):
        monkeypatch.delenv("RAE_CHROME_BROWSER_URL", raising=False)
        _, payload, probe, auto = self._invoke(tmp_path, AutoConnectStatus(True, "Chrome reachable"))
        names = {c["name"] for c in payload["checks"]}
        assert "chrome-mcp:browser-url" in names and "chrome-mcp:auto-connect" not in names
        probe.assert_called_once_with("http://10.0.0.5:9222")
        auto.assert_not_called()

    def test_unreachable_browser_url_is_an_error(self, tmp_path, monkeypatch):
        monkeypatch.delenv("RAE_CHROME_BROWSER_URL", raising=False)
        result, payload, _, _ = self._invoke(tmp_path, AutoConnectStatus(False, "no endpoint"))
        assert result.exit_code == 1
        check = next(c for c in payload["checks"] if c["name"] == "chrome-mcp:browser-url")
        assert check["status"] == "error"


def _serve(handler_body):
    """Serve one fixed /json/version handler; returns (server, base url)."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            handler_body(self)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


class TestBrowserUrlRejects:
    def test_unrelated_json_is_not_chrome(self):
        from reverse_api.browser.chrome import check_browser_url

        for body in (b"{}", b"[]", b'{"error": "bad gateway"}'):
            def reply(h, body=body):
                h.send_response(200)
                h.end_headers()
                h.wfile.write(body)

            server, url = _serve(reply)
            try:
                status = check_browser_url(url)
            finally:
                server.shutdown()
            assert not status.ok, body
            assert "webSocketDebuggerUrl" in status.reason

    def test_truncated_response_is_a_failed_status(self):
        from reverse_api.browser.chrome import check_browser_url

        def reply(h):
            h.send_response(200)
            h.send_header("Content-Length", "500")
            h.end_headers()
            h.wfile.write(b'{"Browser":')
            h.wfile.flush()
            h.close_connection = True

        server, url = _serve(reply)
        try:
            status = check_browser_url(url, timeout=2)
        finally:
            server.shutdown()
        assert not status.ok


def test_config_file_value_reaches_connect_args(tmp_path, monkeypatch):
    """The engines read chrome_browser_url from the config file, not from a passed getter."""
    import reverse_api.browser.chrome as chrome_mcp
    from reverse_api.browser.chrome import chrome_connect_args

    monkeypatch.undo()  # drop the autouse stub so the real config-file reader runs
    monkeypatch.delenv("RAE_CHROME_BROWSER_URL", raising=False)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"chrome_browser_url": "http://10.0.0.5:9222"}))
    monkeypatch.setattr("reverse_api.paths.get_config_path", lambda: config)
    assert chrome_mcp._configured_browser_url() == "http://10.0.0.5:9222"
    assert chrome_connect_args(False) == ["--browserUrl", "http://10.0.0.5:9222"]


def _no_lookup(host):
    raise AssertionError(f"looked up {host}")


class TestBrowserUrlAddress:
    """Chrome answers DevTools only for an IP or localhost Host, so names are sent as addresses."""

    def test_an_address_without_scheme_is_http(self, monkeypatch):
        from reverse_api.browser.chrome import chrome_browser_url

        assert chrome_browser_url(lambda key, default=None: "127.0.0.1:9222") == "http://127.0.0.1:9222"
        monkeypatch.setenv("RAE_CHROME_BROWSER_URL", "chrome:9222")
        assert chrome_browser_url(lambda key, default=None: None) == "http://chrome:9222"

    def test_a_hostname_becomes_its_address(self, monkeypatch):
        from reverse_api.browser.chrome import chrome_connect_args, devtools_url

        monkeypatch.setattr("reverse_api.browser.chrome.socket.gethostbyname", {"chrome": "172.18.0.2"}.__getitem__)
        assert devtools_url("http://chrome:9222") == "http://172.18.0.2:9222"
        assert devtools_url("http://chrome:9222/") == "http://172.18.0.2:9222/"
        assert chrome_connect_args(False, browser_url="http://chrome:9222") == ["--browserUrl", "http://172.18.0.2:9222"]

    def test_ips_localhost_and_https_are_kept(self, monkeypatch):
        from reverse_api.browser.chrome import devtools_url

        monkeypatch.setattr("reverse_api.browser.chrome.socket.gethostbyname", _no_lookup)
        for url in ("http://10.0.0.5:9222", "http://[::1]:9222", "http://localhost:9222", "https://chrome.example.com"):
            assert devtools_url(url) == url

    def test_a_name_that_does_not_resolve_is_kept(self, monkeypatch):
        from reverse_api.browser.chrome import devtools_url

        def fail(host):
            raise socket.gaierror(8, "nodename nor servname provided")

        monkeypatch.setattr("reverse_api.browser.chrome.socket.gethostbyname", fail)
        assert devtools_url("http://nowhere:9222") == "http://nowhere:9222"

    def test_an_invalid_hostname_is_a_failed_check(self):
        """IDNA rejects the empty label before any DNS lookup, with a UnicodeError."""
        from reverse_api.browser.chrome import check_browser_url, devtools_url

        assert devtools_url("http://chrome..internal:9222") == "http://chrome..internal:9222"
        status = check_browser_url("http://chrome..internal:9222", timeout=0.5)
        assert not status.ok and "chrome..internal" in status.reason

    def test_the_preflight_reaches_chrome_by_name(self, monkeypatch):
        """A server that refuses a named Host, as Chrome does, is reached through the address."""
        from reverse_api.browser.chrome import check_browser_url

        def reply(h):
            host = h.headers.get("Host", "").rsplit(":", 1)[0]
            if host not in ("127.0.0.1", "localhost"):
                h.send_response(500)
                h.end_headers()
                h.wfile.write(b"Host header is specified and is not an IP address or localhost.")
                return
            h.send_response(200)
            h.end_headers()
            h.wfile.write(json.dumps({"Browser": "Chrome/158.0", "webSocketDebuggerUrl": "ws://x/devtools/browser/1"}).encode())

        server, url = _serve(reply)
        monkeypatch.setattr("reverse_api.browser.chrome.socket.gethostbyname", {"chrome": "127.0.0.1"}.__getitem__)
        try:
            status = check_browser_url(f"http://chrome:{server.server_port}")
        finally:
            server.shutdown()
        assert status.ok, status.reason
        assert f"(as http://127.0.0.1:{server.server_port})" in status.reason
