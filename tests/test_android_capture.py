"""Android capture on Phone Harness Cloud, and `engineer --har`.

No phone or network is used: the API, adb and mitmdump are faked. What matters most is
that a started cloud phone is always ended, since it bills per minute.
"""

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from reverse_api import android_capture as ac
from reverse_api.cli import engineer

MITM_LIKE_CA = b"""-----BEGIN CERTIFICATE-----
MIIDNTCCAh2gAwIBAgIUY9x2hR0Z3k0pVq8wq3m3J1a1cZ8wDQYJKoZIhvcNAQEL
BQAwKDESMBAGA1UEAwwJbWl0bXByb3h5MRIwEAYDVQQKDAltaXRtcHJveHkwHhcN
"""


def _har(path: Path, n: int = 2) -> Path:
    path.write_text(json.dumps({"log": {"entries": [{"request": {"url": f"https://x/{i}"}} for i in range(n)]}}))
    return path


class TestSubjectHashOld:
    def test_matches_openssl(self, tmp_path):
        """Android names system CAs by OpenSSL's subject_hash_old; ours must agree."""
        key, cert = tmp_path / "k.pem", tmp_path / "c.pem"
        try:
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-keyout",
                    str(key),
                    "-out",
                    str(cert),
                    "-days",
                    "1",
                    "-subj",
                    "/CN=mitmproxy/O=mitmproxy",
                ],
                check=True,
                capture_output=True,
            )
            expected = subprocess.run(
                ["openssl", "x509", "-subject_hash_old", "-noout", "-in", str(cert)],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        except (FileNotFoundError, subprocess.CalledProcessError):
            pytest.skip("openssl not available")
        assert ac.subject_hash_old(cert.read_bytes()) == expected


class TestPhoneHarness:
    def test_requires_key(self):
        with pytest.raises(ac.AndroidCaptureError, match="PHONE_HARNESS_API_KEY"):
            ac.PhoneHarness("")

    def test_wait_ready_returns_adb_block(self):
        ph = ac.PhoneHarness("pck_test")
        states = iter([{"state": "starting"}, {"state": "ready", "adb": {"host": "h", "port": 1, "code": "c"}}])
        with patch.object(ph, "get", side_effect=lambda sid: next(states)):
            info = ph.wait_ready("s1", poll=0, log=lambda m: None)
        assert info["adb"]["host"] == "h"

    def test_wait_ready_fails_fast_on_failed_session(self):
        ph = ac.PhoneHarness("pck_test")
        with patch.object(ph, "get", return_value={"state": "failed"}):
            with pytest.raises(ac.AndroidCaptureError, match="failed"):
                ph.wait_ready("s1", poll=0, log=lambda m: None)


class TestCaptureAlwaysEndsThePhone:
    def _harness(self):
        h = MagicMock()
        h.start.return_value = {"id": "sid1"}
        return h

    def test_ends_session_when_phone_never_gets_ready(self, tmp_path):
        harness = self._harness()
        harness.wait_ready.side_effect = ac.AndroidCaptureError("not ready")
        with (
            patch.object(ac, "_require", side_effect=lambda b: b),
            patch.object(ac, "mitmproxy_ca", return_value=tmp_path / "ca.pem"),
            patch.object(ac, "subject_hash_old", return_value="c8750f0d"),
        ):
            (tmp_path / "ca.pem").write_bytes(MITM_LIKE_CA)
            with pytest.raises(ac.AndroidCaptureError):
                ac.capture(tmp_path / "out.har", url="https://x", harness=harness, log=lambda m: None)
        harness.end.assert_called_once_with("sid1")

    def test_ends_session_and_resets_proxy_when_ca_install_fails(self, tmp_path):
        harness = self._harness()
        harness.wait_ready.return_value = {"state": "ready", "adb": {"host": "h", "port": 5555, "code": "c"}}
        shell_calls = []

        def fake_shell(self, command, check=True, timeout=60):
            shell_calls.append(command)
            if command.startswith("unlock"):
                return "unlocked"
            return "permission denied"  # the CA script output lacks the cert name

        with (
            patch.object(ac, "_require", side_effect=lambda b: b),
            patch.object(ac, "mitmproxy_ca", return_value=tmp_path / "ca.pem"),
            patch.object(ac, "subject_hash_old", return_value="c8750f0d"),
            patch.object(ac.Adb, "shell", fake_shell),
            patch.object(ac.Adb, "run", return_value=""),
            patch.object(ac.subprocess, "run"),
        ):
            (tmp_path / "ca.pem").write_bytes(MITM_LIKE_CA)
            with pytest.raises(ac.AndroidCaptureError, match="trust the proxy certificate"):
                ac.capture(tmp_path / "out.har", url="https://x", harness=harness, log=lambda m: None)
        assert "settings put global http_proxy :0" in shell_calls
        harness.end.assert_called_once_with("sid1")


class TestEngineerHar:
    def test_imports_har_into_new_run_and_engineers_it(self, tmp_path):
        har = _har(tmp_path / "capture.har")
        runner = CliRunner()
        with (
            patch("reverse_api.cli.get_har_dir", return_value=tmp_path / "run"),
            patch("reverse_api.cli.session_manager") as sm,
            patch("reverse_api.cli.run_engineer") as mock_run,
        ):
            (tmp_path / "run").mkdir()
            result = runner.invoke(engineer, ["--har", str(har), "-p", "client for search"])
        assert result.exit_code == 0, result.output
        assert (tmp_path / "run" / "recording.har").read_text() == har.read_text()
        assert sm.add_run.call_args.kwargs["prompt"] == "client for search"
        kwargs = mock_run.call_args.kwargs
        assert kwargs["is_fresh"] is True and kwargs["prompt"] == "client for search"

    def test_rejects_a_file_that_is_not_a_har(self, tmp_path):
        bad = tmp_path / "bad.har"
        bad.write_text("{}")
        runner = CliRunner()
        with patch("reverse_api.cli.run_engineer") as mock_run:
            result = runner.invoke(engineer, ["--har", str(bad)])
        assert result.exit_code != 0
        assert "not a HAR file" in result.output
        mock_run.assert_not_called()
