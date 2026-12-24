"""Chrome DevTools MCP provider: package pin and auto-connect detection.

Headed chrome-mcp runs attach to the user's own Chrome through ``--autoConnect``,
which only works after remote debugging is enabled at chrome://inspect/#remote-debugging.
Chrome then writes ``DevToolsActivePort`` into its user data directory; that file plus
an open port is what chrome-devtools-mcp looks for.

A Chrome on another host or in a container (no shared user data directory) is reached
instead through ``chrome_browser_url`` in the config or ``RAE_CHROME_BROWSER_URL``: rae then
passes ``--browserUrl`` to chrome-devtools-mcp and skips auto-connect. Chrome answers DevTools
requests only when their Host is an IP or localhost, so a hostname is sent as its address.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Pinned to a minor line: tool signatures change between releases (1.12 requires pageId).
CHROME_DEVTOOLS_MCP_PACKAGE = "chrome-devtools-mcp@1.12.0"

AUTO_CONNECT_SETUP = (
    "enable remote debugging in Chrome 146+ at chrome://inspect/#remote-debugging "
    "(click \"Enable auto-connect\"), keep Chrome open, or run with --headless"
)
BROWSER_URL_SETUP = (
    "start that Chrome with --remote-debugging-port, fix chrome_browser_url or RAE_CHROME_BROWSER_URL, "
    "or run with --headless"
)
INVALID_BROWSER_URL = "the Chrome browser url is not a DevTools address such as http://127.0.0.1:9222"


@dataclass(frozen=True)
class AutoConnectStatus:
    ok: bool
    reason: str
    setup: str = AUTO_CONNECT_SETUP

    @property
    def message(self) -> str:
        return self.reason if self.ok else f"{self.reason}; {self.setup}"


def chrome_user_data_dir() -> Path | None:
    """Default user data directory of stable Google Chrome, the channel --autoConnect uses."""
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        return Path(local) / "Google" / "Chrome" / "User Data" if local else None
    elif sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
    else:
        # Chrome on Linux prefers CHROME_CONFIG_HOME over XDG_CONFIG_HOME.
        config_home = os.environ.get("CHROME_CONFIG_HOME") or os.environ.get("XDG_CONFIG_HOME")
        return Path(config_home or Path.home() / ".config") / "google-chrome"


def check_auto_connect(user_data_dir: Path | None = None, timeout: float = 1.0) -> AutoConnectStatus:
    """Report whether a running Chrome accepts auto-connect, without launching anything."""
    data_dir = user_data_dir if user_data_dir is not None else chrome_user_data_dir()
    if data_dir is None:
        return AutoConnectStatus(False, "could not locate the Chrome profile directory")
    port_file = data_dir / "DevToolsActivePort"
    try:
        lines = port_file.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return AutoConnectStatus(False, "Chrome remote debugging is not enabled")
    except (OSError, UnicodeError) as e:
        return AutoConnectStatus(False, f"could not read {port_file}: {e}")
    first = lines[0].strip() if lines else ""
    if not first:
        return AutoConnectStatus(False, f"could not read {port_file}: the file is empty")
    try:
        port = int(first)
    except ValueError:
        return AutoConnectStatus(False, f"could not read {port_file}: invalid port {first!r}")
    if not 0 < port < 65536:
        return AutoConnectStatus(False, f"could not read {port_file}: invalid port {port}")
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            pass
    except OSError:
        return AutoConnectStatus(False, f"Chrome is not running with remote debugging on port {port}")
    return AutoConnectStatus(True, f"Chrome remote debugging reachable on port {port}")


def _configured_browser_url() -> Any:
    """``chrome_browser_url`` from the config file (engines have no loaded config at hand)."""
    from ..config import ConfigManager
    from ..paths import get_config_path

    return ConfigManager(get_config_path()).get("chrome_browser_url")


def chrome_browser_url(config_get: Callable[..., Any] | None = None) -> str | None:
    """DevTools HTTP endpoint of a running Chrome to attach to, or None for auto-connect.

    ``RAE_CHROME_BROWSER_URL`` overrides the ``chrome_browser_url`` config key. ``config_get``
    reads the key from an already loaded config; without it the config file is read.
    An address without a scheme, such as ``127.0.0.1:9222``, is taken as http.
    """
    value: Any = os.environ.get("RAE_CHROME_BROWSER_URL", "").strip()
    if not value:
        try:
            value = config_get("chrome_browser_url") if config_get is not None else _configured_browser_url()
        except Exception:
            return None
    url = str(value or "").strip()
    return _with_scheme(url) if url else None


def _with_scheme(url: str) -> str:
    return url if "://" in url else f"http://{url}"


def is_browser_url(value: str) -> bool:
    """Whether ``value`` can be a DevTools address: http or https, a host, a port that exists, and no spaces."""
    url = _with_scheme(value.strip())
    if any(char.isspace() for char in url):  # urlsplit drops line breaks, and takes spaces in a host
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        return parts.scheme in ("http", "https") and bool(parts.hostname) and parts.port != 0
    except ValueError:  # a port over 65535 or not a number, or a broken IPv6 address
        return False


def devtools_url(url: str) -> str:
    """``url`` as chrome-devtools-mcp and the preflight send it: an http hostname becomes its IPv4 address.

    Chrome rejects a DevTools request whose Host is a name (``http://chrome:9222`` from a
    compose file) with a 500. https is left alone: a proxy in front of Chrome needs its name.
    """
    try:
        parts = urllib.parse.urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return url
    if parts.scheme != "http" or not host or host == "localhost":
        return url
    try:
        ipaddress.ip_address(host)
        return url
    except ValueError:
        pass
    try:
        address = socket.gethostbyname(host)
    except (OSError, UnicodeError):  # UnicodeError: an invalid label such as chrome..internal
        return url  # the preflight reports the lookup failure
    return urllib.parse.urlunsplit(parts._replace(netloc=address if port is None else f"{address}:{port}"))


def chrome_connect_args(headless: bool, browser_url: str | None = None) -> list[str]:
    """chrome-devtools-mcp flags choosing how to reach Chrome.

    ``--headless`` launches its own Chrome, on a profile no other run shares; a browser URL attaches to that Chrome;
    otherwise ``--autoConnect`` attaches to the local Chrome.
    """
    if headless:
        return ["--headless", "--isolated"]
    url = browser_url if browser_url is not None else chrome_browser_url()
    if url:
        return ["--browserUrl", devtools_url(url)]
    return ["--autoConnect"]


def check_browser_url(url: str, timeout: float = 3.0) -> AutoConnectStatus:
    """Report whether a DevTools endpoint answers ``/json/version``, without opening a page."""
    if not is_browser_url(url):  # the value is left out: it can be a whole prompt, pasted in the wrong place
        return AutoConnectStatus(False, INVALID_BROWSER_URL, BROWSER_URL_SETUP)
    target = devtools_url(url)
    endpoint = target.rstrip("/") + "/json/version"
    try:
        with urllib.request.urlopen(endpoint, timeout=timeout) as resp:  # noqa: S310 - user-configured URL
            info = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
        return AutoConnectStatus(False, f"no Chrome DevTools endpoint at {url} ({e})", BROWSER_URL_SETUP)
    # Any JSON is not enough: a wrong port or a proxy can answer with {} or an error object.
    if not isinstance(info, dict) or not info.get("webSocketDebuggerUrl"):
        return AutoConnectStatus(
            False, f"{url} answered, but not as a Chrome DevTools endpoint (no webSocketDebuggerUrl)", BROWSER_URL_SETUP
        )
    via = f" (as {target})" if target != url else ""
    return AutoConnectStatus(True, f"{info.get('Browser') or 'Chrome'} reachable at {url}{via}")


def socket_at(url: str, timeout: float = 3.0) -> str:
    """The WebSocket address of the Chrome whose DevTools answer at ``url``."""
    with urllib.request.urlopen(devtools_url(url).rstrip("/") + "/json/version", timeout=timeout) as resp:  # noqa: S310 - configured, or rae's own
        return str(json.loads(resp.read().decode("utf-8"))["webSocketDebuggerUrl"])


def user_chrome_socket() -> str:
    """The WebSocket address of the user's Chrome; call it once ``check_chrome_connection`` is ok. A Chrome that allows
    remote debugging from its settings page answers no HTTP request: its file gives the port and the path."""
    if url := chrome_browser_url():
        return socket_at(url)
    data_dir = chrome_user_data_dir()
    port, path = ((data_dir or Path()) / "DevToolsActivePort").read_text(encoding="utf-8").split()[:2]
    return f"ws://127.0.0.1:{port}{path}"


def check_chrome_connection(config_get: Callable[..., Any] | None = None) -> tuple[str, AutoConnectStatus]:
    """Preflight for headed chrome-mcp: the check name and its status."""
    url = chrome_browser_url(config_get)
    if url:
        return "chrome-mcp:browser-url", check_browser_url(url)
    return "chrome-mcp:auto-connect", check_auto_connect()
