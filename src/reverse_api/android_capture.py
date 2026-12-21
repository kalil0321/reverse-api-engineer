"""Capture an Android app's HTTPS traffic on a Phone Harness Cloud phone.

The flow: start a cloud Android phone, connect over ADB, trust mitmproxy's CA as a system
certificate (the phones are rooted userdebug builds), route the phone's traffic to a local
mitmdump through ``adb reverse``, open the app or URL, then undo the proxy, end the session
and hand the HAR to the engineer.

Needs ``adb`` and ``mitmdump`` on PATH and a Phone Harness account API key in
``PHONE_HARNESS_API_KEY``. Billing runs from session start to session end, so every exit
path ends the session.
"""

from __future__ import annotations

import base64
import hashlib
import os
import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

API_BASE = os.environ.get("PHONE_HARNESS_API_URL", "https://api.phone-harness.com")
PROXY_PORT = 8080
REMOTE_DIR = "/data/local/tmp/rae"

# Copies the system CAs plus ours onto a tmpfs over the conscrypt APEX store (Android 14+),
# in init's namespace and then in every process namespace, so apps started afterwards and
# already-running ones both trust the proxy. Needs root, which the cloud phones grant.
INSTALL_CA_SCRIPT = r"""
set -e
CA=/apex/com.android.conscrypt/cacerts
mkdir -p {dir}/ca && rm -f {dir}/ca/*
cp $CA/* {dir}/ca/ 2>/dev/null || true
cp /system/etc/security/cacerts/* {dir}/ca/ 2>/dev/null || true
cp {dir}/{cert} {dir}/ca/
chmod 644 {dir}/ca/*
mounted() {{ grep -q " $CA tmpfs" /proc/self/mounts; }}
mounted || mount -t tmpfs tmpfs $CA
cp {dir}/ca/* $CA/ && chmod 644 $CA/*
for p in $(ls /proc | grep -E '^[0-9]+$'); do
  [ "$(readlink /proc/$p/ns/mnt)" = "$(readlink /proc/1/ns/mnt)" ] && continue
  nsenter --mount=/proc/$p/ns/mnt -- sh -c \
    "grep -q ' $CA tmpfs' /proc/self/mounts || {{ mount -t tmpfs tmpfs $CA && cp {dir}/ca/* $CA/ && chmod 644 $CA/*; }}" \
    2>/dev/null || true
done
ls $CA/{cert}
"""


class AndroidCaptureError(RuntimeError):
    pass


def subject_hash_old(cert_pem: bytes) -> str:
    """OpenSSL's ``-subject_hash_old``: MD5 of the DER subject, first 4 bytes little-endian.

    Android names its system certificates ``<hash>.0``.
    """
    from cryptography import x509

    cert = x509.load_pem_x509_certificate(cert_pem)
    digest = hashlib.md5(cert.subject.public_bytes()).digest()  # noqa: S324 - fixed by Android, not security
    return f"{int.from_bytes(digest[:4], 'little'):08x}"


def mitmproxy_ca(confdir: Path | None = None) -> Path:
    """Path of mitmproxy's CA certificate, generating it on first use."""
    confdir = confdir or Path.home() / ".mitmproxy"
    cert = confdir / "mitmproxy-ca-cert.pem"
    if not cert.exists():
        proc = subprocess.Popen(
            [_require("mitmdump"), "--listen-port", "0", "--set", f"confdir={confdir}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.time() + 20
            while not cert.exists() and time.time() < deadline:
                time.sleep(0.3)
        finally:
            proc.terminate()
            proc.wait(timeout=10)
    if not cert.exists():
        raise AndroidCaptureError(f"mitmproxy did not create its CA at {cert}")
    return cert


def _require(binary: str) -> str:
    path = shutil.which(binary)
    if not path:
        hint = {
            "adb": "install Android platform-tools (brew install android-platform-tools, or apt install adb)",
            "mitmdump": "install mitmproxy (uv tool install mitmproxy, or brew install mitmproxy)",
        }.get(binary, "")
        raise AndroidCaptureError(f"{binary} not found on PATH; {hint}")
    return path


class PhoneHarness:
    """The few Phone Harness Cloud calls a capture needs."""

    def __init__(self, api_key: str, base: str = API_BASE, session: requests.Session | None = None):
        if not api_key:
            raise AndroidCaptureError("PHONE_HARNESS_API_KEY is not set; create a key at https://phone-harness.com/dashboard (API keys)")
        self.base = base.rstrip("/")
        self.http = session or requests.Session()
        self.http.headers["Authorization"] = f"Bearer {api_key}"

    def _call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        resp = self.http.request(method, f"{self.base}{path}", timeout=30, **kwargs)
        if resp.status_code >= 400:
            raise AndroidCaptureError(f"Phone Harness {method} {path}: HTTP {resp.status_code} {resp.text[:300]}")
        return resp.json() if resp.content else {}

    def start(self, timeout_seconds: int) -> dict[str, Any]:
        return self._call("POST", "/sessions", json={"timeout_seconds": timeout_seconds})

    def get(self, sid: str) -> dict[str, Any]:
        return self._call("GET", f"/sessions/{sid}")

    def end(self, sid: str) -> None:
        self._call("DELETE", f"/sessions/{sid}")

    def wait_ready(self, sid: str, timeout: float = 240, poll: float = 3, log: Callable[[str], None] = print) -> dict:
        deadline = time.time() + timeout
        state = None
        while time.time() < deadline:
            info = self.get(sid)
            if info.get("state") != state:
                state = info.get("state")
                log(f"phone {sid}: {state}")
            if state == "ready" and info.get("adb"):
                return info
            if state in {"ended", "failed", "closed"}:
                raise AndroidCaptureError(f"phone session {sid} {state} before it was ready")
            time.sleep(poll)
        raise AndroidCaptureError(f"phone session {sid} not ready after {timeout:.0f}s")


@dataclass
class Adb:
    serial: str
    binary: str = "adb"

    def run(self, *args: str, check: bool = True, timeout: float = 60) -> str:
        proc = subprocess.run([self.binary, "-s", self.serial, *args], capture_output=True, text=True, timeout=timeout)
        if check and proc.returncode != 0:
            raise AndroidCaptureError(f"adb {' '.join(args[:2])} failed: {(proc.stderr or proc.stdout).strip()}")
        return proc.stdout.strip()

    def shell(self, command: str, check: bool = True, timeout: float = 60) -> str:
        return self.run("shell", command, check=check, timeout=timeout)


@dataclass
class CaptureResult:
    har_path: Path
    entries: int
    session_id: str


def capture(
    har_path: Path,
    *,
    url: str | None = None,
    package: str | None = None,
    duration: int | None = None,
    session_minutes: int = 10,
    api_key: str | None = None,
    log: Callable[[str], None] = print,
    wait_for_user: Callable[[], None] | None = None,
    harness: PhoneHarness | None = None,
) -> CaptureResult:
    """Runs one capture on a fresh cloud phone and writes its HAR to ``har_path``.

    With ``duration`` the capture lasts that many seconds; otherwise ``wait_for_user`` is
    called (e.g. waits for Enter) while the user drives the app in the live viewer.
    """
    adb_bin = _require("adb")
    mitmdump = _require("mitmdump")
    cert = mitmproxy_ca()
    cert_name = f"{subject_hash_old(cert.read_bytes())}.0"
    harness = harness or PhoneHarness(api_key or os.environ.get("PHONE_HARNESS_API_KEY", ""))
    har_path = Path(har_path)
    har_path.parent.mkdir(parents=True, exist_ok=True)

    session = harness.start(timeout_seconds=session_minutes * 60)
    sid = session.get("id") or session.get("session", {}).get("id")
    if not sid:
        raise AndroidCaptureError(f"Phone Harness returned no session id: {session}")
    log(f"started cloud phone {sid} (ends by itself after {session_minutes} min)")
    proxy = None
    adb: Adb | None = None
    try:
        info = harness.wait_ready(sid, log=log)
        if info.get("watch_url"):
            log(f"live view: {info['watch_url']}")
        a = info["adb"]
        adb = Adb(f"{a['host']}:{a['port']}", adb_bin)
        subprocess.run([adb_bin, "connect", adb.serial], capture_output=True, text=True, timeout=60, check=False)
        if "unlocked" not in adb.shell(f"unlock {a['code']}", check=False):
            raise AndroidCaptureError("the phone did not accept its ADB unlock code")

        adb.shell(f"mkdir -p {REMOTE_DIR}")
        adb.run("push", str(cert), f"{REMOTE_DIR}/{cert_name}")
        script = INSTALL_CA_SCRIPT.format(dir=REMOTE_DIR, cert=cert_name)
        adb.shell(f"echo {base64.b64encode(script.encode()).decode()} | base64 -d > {REMOTE_DIR}/ca.sh")
        out = adb.shell(f"su 0 sh {REMOTE_DIR}/ca.sh", check=False, timeout=180)
        if cert_name not in out:
            raise AndroidCaptureError(f"could not trust the proxy certificate on the phone: {out[-300:]}")
        log("mitmproxy CA trusted as a system certificate")

        proxy = subprocess.Popen(
            [mitmdump, "--listen-host", "127.0.0.1", "-p", str(PROXY_PORT), "--set", f"hardump={har_path}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(2)
        adb.run("reverse", f"tcp:{PROXY_PORT}", f"tcp:{PROXY_PORT}")
        adb.shell(f"settings put global http_proxy 127.0.0.1:{PROXY_PORT}")
        log("phone traffic now goes through mitmproxy")

        if package:
            adb.shell(f"am force-stop {package}", check=False)
        if url:
            target = f" {package}" if package else ""
            adb.shell(f"am start -a android.intent.action.VIEW -d '{url}'{target}", check=False)
            log(f"opened {url}")
        elif package:
            adb.shell(f"monkey -p {package} -c android.intent.category.LAUNCHER 1", check=False)
            log(f"launched {package}")

        if duration:
            log(f"capturing for {duration}s")
            time.sleep(duration)
        elif wait_for_user:
            wait_for_user()
    finally:
        if adb is not None:
            adb.shell("settings put global http_proxy :0", check=False)
            adb.run("reverse", "--remove-all", check=False)
            subprocess.run([adb_bin, "disconnect", adb.serial], capture_output=True, timeout=30, check=False)
        if proxy is not None:
            proxy.send_signal(signal.SIGINT)  # mitmdump writes the HAR on a clean shutdown
            try:
                proxy.wait(timeout=60)
            except subprocess.TimeoutExpired:
                proxy.kill()
        try:
            harness.end(sid)
            log(f"ended cloud phone {sid}")
        except AndroidCaptureError as exc:
            log(f"could not end phone {sid}: {exc}")

    if not har_path.exists():
        raise AndroidCaptureError("mitmproxy wrote no HAR")
    import json

    entries = len(json.loads(har_path.read_text(encoding="utf-8", errors="replace"))["log"]["entries"])
    return CaptureResult(har_path=har_path, entries=entries, session_id=sid)
