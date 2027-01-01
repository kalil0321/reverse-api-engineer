"""Tests for post-generation secret scanning in generated client directories."""

import base64
import json
import os
import secrets
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from reverse_api.checks.report import read_report
from reverse_api.checks.secrets import format_findings, scan_output_dir, without_secrets
from reverse_api.cli.agent import agent
from reverse_api.cli.engineer import engineer
from reverse_api.output.payload import ERROR_KINDS, _build_agent_payload, _build_engineer_payload

from .clock import clock
from .fake_secrets import fake_secret

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def _b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("ascii")).rstrip(b"=").decode("ascii")


FAKE_JWT = ".".join(
    [
        _b64url('{"alg":"HS256","typ":"JWT"}'),
        _b64url('{"sub":"1234567890","name":"Test"}'),
        _b64url("dummy-signature-for-unit-test-only"),
    ]
)
FAKE_GH_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
FAKE_SK_KEY = "sk-" + "proj-" + "aBcDeFgHiJkLmNoPqRsTuVwX"
FAKE_SESSION = "s3ss10n_9f8e7d6c5b4a3210"


def _write_clean_client(scripts_dir: Path) -> Path:
    scripts_dir.mkdir(parents=True, exist_ok=True)
    client = scripts_dir / "api_client.py"
    client.write_text(
        'import os\n'
        'API_KEY = os.environ.get("ACME_API_KEY", "")\n'
        'HEADERS = {"Authorization": f"Bearer {API_KEY}"}\n',
        encoding="utf-8",
    )
    (scripts_dir / ".env").write_text(
        f"ACME_API_KEY={FAKE_SESSION}\n"
        "ACME_BASE_URL=https://api.example.com/v1\n"
        "ACME_DEBUG=false\n"
        "ACME_TIMEOUT=30\n",
        encoding="utf-8",
    )
    (scripts_dir / ".env.example").write_text(
        "ACME_API_KEY=your_api_key_here\n"
        "ACME_BASE_URL=https://api.example.com/v1\n",
        encoding="utf-8",
    )
    (scripts_dir / ".gitignore").write_text(".env\n", encoding="utf-8")
    (scripts_dir / "README.md").write_text(
        "Set `ACME_API_KEY` in `.env` (see `https://api.example.com/v1`).\n",
        encoding="utf-8",
    )
    return client


def test_clean_dotenv_backed_output_passes(tmp_path: Path) -> None:
    client = _write_clean_client(tmp_path / "scripts" / "r1")
    assert scan_output_dir(client) == []

    agent_payload = _build_agent_payload(
        {"run_id": "r1", "mode": "auto", "script_path": str(client), "usage": {}},
        prompt="capture acme",
        url="https://api.example.com",
    )
    engineer_payload = _build_engineer_payload(
        {"script_path": str(client), "usage": {}},
        run_id="r1",
        prompt="refine acme",
        fresh=False,
    )
    assert agent_payload["status"] == "ok"
    assert engineer_payload["status"] == "ok"


def test_env_value_leaked_into_client_code_is_flagged(tmp_path: Path) -> None:
    scripts_dir = tmp_path / "scripts" / "r1"
    client = _write_clean_client(scripts_dir)
    client.write_text(f'TOKEN = "{FAKE_SESSION}"\n', encoding="utf-8")

    findings = scan_output_dir(client)
    assert len(findings) == 1
    assert findings[0].path == client
    assert findings[0].line == 1
    assert "ACME_API_KEY" in findings[0].reason


def test_env_value_leaked_into_env_example_is_flagged(tmp_path: Path) -> None:
    scripts_dir = tmp_path / "scripts" / "r1"
    client = _write_clean_client(scripts_dir)
    env_example = scripts_dir / ".env.example"
    env_example.write_text(f"ACME_API_KEY={FAKE_SESSION}\n", encoding="utf-8")

    findings = scan_output_dir(client)
    assert len(findings) == 1
    assert findings[0].path == env_example
    assert findings[0].line == 1


def test_hardcoded_secret_patterns_without_dotenv_are_flagged(tmp_path: Path) -> None:
    scripts_dir = tmp_path / "scripts" / "r2"
    scripts_dir.mkdir(parents=True)
    client = scripts_dir / "api_client.py"
    client.write_text(
        f'JWT = "{FAKE_JWT}"\n'
        f'AUTH = "Bearer {FAKE_SESSION}"\n'
        f'GH = "{FAKE_GH_TOKEN}"\n'
        f'SK = "{FAKE_SK_KEY}"\n'
        'COOKIE = "session_id=9f8e7d6c5b4a3210abcdef"\n',
        encoding="utf-8",
    )

    findings = scan_output_dir(client)
    assert [f.line for f in findings] == [1, 2, 3, 4, 5]
    assert "JWT" in findings[0].reason
    assert "Bearer" in findings[1].reason
    assert "GitHub" in findings[2].reason
    assert "API key" in findings[3].reason
    assert "credential" in findings[4].reason


def test_placeholders_and_skipped_dirs_and_binaries_are_ignored(tmp_path: Path) -> None:
    scripts_dir = tmp_path / "scripts" / "r3"
    scripts_dir.mkdir(parents=True)
    client = scripts_dir / "api_client.py"
    client.write_text(
        'TOKEN = "Bearer YOUR_API_TOKEN_HERE"\n'
        'API_KEY = "YOUR_PLACEHOLDER_API_KEY_12345"\n'
        'AUTH = "Bearer ${ACME_ACCESS_TOKEN}"\n'
        'SESSION_COOKIE = "ACME_SESSION_COOKIE_NAME"\n',
        encoding="utf-8",
    )
    node_modules = scripts_dir / "node_modules" / "pkg"
    node_modules.mkdir(parents=True)
    (node_modules / "index.js").write_text(f'const k = "{FAKE_GH_TOKEN}";\n', encoding="utf-8")
    (scripts_dir / "blob.bin").write_bytes(b"\x00\x01" + FAKE_GH_TOKEN.encode("ascii"))

    assert scan_output_dir(client) == []


def test_json_payloads_report_secret_in_output_without_leaking_value(tmp_path: Path) -> None:
    assert "secret_in_output" in ERROR_KINDS
    # Include a keyword like "timeout" in the directory name to ensure _classify_error
    # never overrides secret_in_output with "network".
    scripts_dir = tmp_path / "timeout-api"
    client = _write_clean_client(scripts_dir)
    client.write_text(f'line1 = 1\nTOKEN = "{FAKE_SESSION}"\n', encoding="utf-8")

    for payload in (
        _build_agent_payload(
            {"run_id": "r1", "mode": "auto", "script_path": str(client), "usage": {}},
            prompt="capture",
            url=None,
        ),
        _build_engineer_payload(
            {"script_path": str(client), "usage": {}},
            run_id="r1",
            prompt="refine",
            fresh=False,
        ),
    ):
        assert payload["status"] == "error"
        assert payload["error_kind"] == "secret_in_output"
        assert f"{client}:2" in payload["error"]
        assert FAKE_SESSION not in payload["error"]


def test_nonexistent_script_path_returns_no_findings(tmp_path: Path) -> None:
    assert scan_output_dir(tmp_path / "missing.py") == []


def test_interpolated_cookie_and_bearer_headers_are_ignored(tmp_path: Path) -> None:
    scripts_dir = tmp_path / "scripts" / "r4"
    scripts_dir.mkdir(parents=True)
    client = scripts_dir / "client.py"
    client.write_text(
        '"Cookie": "acme_session={0}; acme_csrf={1}".format(s, c)\n'
        'cookie = "acme_session=%s; acme_csrf=%s" % (s, c)\n'
        '$cookie = "acme_session=$env:ACME_SESSION_COOKIE"\n'
        'cookie = "acme_session=#{cookie}"\n'
        'auth = "Bearer $env:ACME_ACCESS_TOKEN"\n'
        'auth = "Bearer %s_token_placeholder_value"\n',
        encoding="utf-8",
    )
    assert scan_output_dir(client) == []


def test_env_non_secret_urls_paths_and_mime_types_are_ignored_while_inline_comment_secrets_caught(tmp_path: Path) -> None:
    scripts_dir = tmp_path / "scripts" / "r5"
    scripts_dir.mkdir(parents=True)
    (scripts_dir / ".env").write_text(
        "ACME_URL=https://api.acme.com/v1/items?limit=50\n"
        "ACME_PATH=/api/v1/orders/list\n"
        "ACME_ACCEPT=application/json\n"
        f"ACME_API_KEY={FAKE_SESSION} # from login response\n"
        f"ACME_SIGNED_URL=https://api.acme.com/v1/items?api_key={FAKE_SESSION}\n",
        encoding="utf-8",
    )
    client = scripts_dir / "client.py"
    client.write_text(
        'URL = "https://api.acme.com/v1/items?limit=50"\n'
        'PATH = "/api/v1/orders/list"\n'
        'ACCEPT = "application/json"\n',
        encoding="utf-8",
    )
    assert scan_output_dir(client) == []

    # Inline comment must not hide the live value from Tier A detection.
    leaked = scripts_dir / "README.md"
    leaked.write_text(f"curl -H 'X-Key: {FAKE_SESSION}'\n", encoding="utf-8")
    findings = scan_output_dir(client)
    assert len(findings) == 1
    assert findings[0].path == leaked
    assert findings[0].line == 1


def test_a_long_line_of_jwt_prefixes_scans_in_linear_time(tmp_path: Path) -> None:
    clients = {}
    for size in (256 * 1024, 1024 * 1024):  # four times the text
        clients[size] = tmp_path / str(size) / "api_client.py"
        clients[size].parent.mkdir()
        clients[size].write_text("eyJ" * (size // 3), encoding="utf-8")
    best = dict.fromkeys(clients, float("inf"))
    for _ in range(5):  # alternated, so a busy machine slows both sizes alike
        for size, client in clients.items():
            started = clock()
            assert scan_output_dir(client) == []
            best[size] = min(best[size], clock() - started)
    assert best[1024 * 1024] < max(best[256 * 1024] * 8, 0.05)


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("creating symlinks needs a privilege here")


def test_links_out_of_the_client_folder_are_never_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "notes.py").write_text(f'GH = "{FAKE_GH_TOKEN}"\n', encoding="utf-8")
    (outside / "dotenv").write_text(f"ACME_API_KEY={FAKE_SESSION}\n", encoding="utf-8")
    scripts_dir = tmp_path / "scripts" / "r1"
    scripts_dir.mkdir(parents=True)
    client = scripts_dir / "api_client.py"
    client.write_text(f'ID = "{FAKE_SESSION}"\n', encoding="utf-8")
    _symlink_or_skip(scripts_dir / "linked.py", outside / "notes.py")
    _symlink_or_skip(scripts_dir / "linked_dir", outside)
    _symlink_or_skip(scripts_dir / ".env", outside / "dotenv")

    assert scan_output_dir(client) == []


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs are POSIX")
def test_a_fifo_is_never_opened(tmp_path: Path) -> None:
    client = _write_clean_client(tmp_path / "scripts" / "r1")
    os.mkfifo(client.parent / "pipe.py")

    assert scan_output_dir(client) == []


def test_dotenv_is_read_only_up_to_the_size_limit(tmp_path: Path) -> None:
    scripts_dir = tmp_path / "scripts" / "r1"
    client = _write_clean_client(scripts_dir)
    late = fake_secret("late")
    padding = "# " + "-" * 1021 + "\n"
    (scripts_dir / ".env").write_text(f"ACME_API_KEY={FAKE_SESSION}\n" + padding * 2048 + f"ACME_LATE_TOKEN={late}\n", encoding="utf-8")
    client.write_text(f'A = "{FAKE_SESSION}"\nB = "{late}"\n', encoding="utf-8")

    assert [f.line for f in scan_output_dir(client)] == [1]


def test_dependency_folders_are_pruned_before_the_walk_enters_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _write_clean_client(tmp_path / "scripts" / "r1")
    (client.parent / "node_modules" / "pkg").mkdir(parents=True)
    (client.parent / ".venv" / "lib").mkdir(parents=True)
    listed: list[Path] = []
    real_scandir = os.scandir

    def spy(path="."):
        listed.append(Path(os.fspath(path)))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", spy)

    assert scan_output_dir(client) == []
    assert client.parent in listed
    assert not [p for p in listed if {"node_modules", ".venv"} & set(p.parts)]


@pytest.mark.parametrize("name", [".venv", "venv"])
def test_code_of_a_python_environment_does_not_fail_the_run(tmp_path: Path, name: str) -> None:
    client = _write_clean_client(tmp_path / "scripts" / "r1")
    vendored = client.parent / name / "lib" / "python3.13" / "site-packages" / "urllib3" / "util"
    vendored.mkdir(parents=True)
    (vendored / "url.py").write_text(f'"""For example ``http://username:{fake_secret()}@host.com:80``."""\n', encoding="utf-8")

    for payload in _payloads(client):
        assert (payload["status"], payload["error"]) == ("ok", None)


def _payloads(client: Path) -> tuple[dict, dict]:
    return (
        _build_agent_payload({"run_id": "r1", "mode": "auto", "script_path": str(client), "usage": {}}, prompt="p", url=None),
        _build_engineer_payload({"script_path": str(client), "usage": {}}, run_id="r1", prompt=None, fresh=False),
    )


@pytest.mark.parametrize("with_dotenv", [True, False])
def test_a_url_that_does_not_parse_is_a_finding_and_never_reaches_the_json(tmp_path: Path, with_dotenv: bool) -> None:
    password = fake_secret("pw")
    # The full-width colon makes urlsplit reject the host, quoting it in its error.
    url = f"https://rae:{password}@proxy.acme.test\uff1a8080/"
    scripts_dir = tmp_path / "scripts" / "r1"
    scripts_dir.mkdir(parents=True)
    if with_dotenv:
        (scripts_dir / ".env").write_text(f"ACME_PROXY={url}\n", encoding="utf-8")
    client = scripts_dir / "api_client.py"
    client.write_text(f'password = "{url}"\n', encoding="utf-8")

    for payload in _payloads(client):
        assert payload["error_kind"] == "secret_in_output"
        assert password not in json.dumps(payload)


def test_a_scanner_failure_reports_no_exception_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = fake_secret()

    def fail(script_path: object) -> list:
        raise ValueError(f"netloc 'rae:{secret}@host' contains invalid characters")

    monkeypatch.setattr("reverse_api.output.payload.scan_output_dir", fail)
    client = _write_clean_client(tmp_path / "scripts" / "r1")

    for payload in _payloads(client):
        assert payload["status"] == "error"
        assert payload["error_kind"] == "secret_in_output"
        assert secret not in payload["error"]


def test_findings_never_show_a_value_in_a_file_name_or_a_dotenv_key(tmp_path: Path) -> None:
    scripts_dir = tmp_path / "scripts" / "r1"
    client = _write_clean_client(scripts_dir)
    keyed, cookie = fake_secret("k"), fake_secret("c")
    (scripts_dir / ".env").write_text(
        f"ACME_API_KEY={FAKE_SESSION}\n{FAKE_SESSION}TOKEN={keyed}\nCookie: {cookie}={keyed}x\n",
        encoding="utf-8",
    )
    (scripts_dir / f"notes-{FAKE_SESSION}.md").write_text(f"{FAKE_SESSION}\n", encoding="utf-8")
    (scripts_dir / f"{FAKE_GH_TOKEN}.md").write_text(f'GH = "{FAKE_GH_TOKEN}"\n{keyed}x\n', encoding="utf-8")

    findings = scan_output_dir(client)
    shown = format_findings(findings) + "".join(f"{f.path} {f.reason}" for f in findings)
    assert len(findings) == 3
    for value in (FAKE_SESSION, FAKE_GH_TOKEN, cookie):
        assert value not in shown


def _token() -> str:
    return fake_secret("Zk9") + fake_secret("_")


@pytest.mark.parametrize(
    "line",
    [
        'ACME_API_KEY = "{}"',
        'ACME_API_KEY="{}"',
        "const acmeApiKey = '{}';",
        'headers = {{"x-acme-api-key": "{}"}}',
        'api_key: str = "{}"',
        'self.acme_session_id = "{}"',
        'acmeToken := "{}"',
    ],
)
def test_a_credential_name_after_any_prefix_is_caught(tmp_path: Path, line: str) -> None:
    client = tmp_path / "api_client.py"
    client.write_text(line.format(_token()) + "\n", encoding="utf-8")

    assert [(f.line, f.reason) for f in scan_output_dir(client)] == [(1, "hardcoded credential literal")]


def test_an_unquoted_value_in_env_example_is_caught_without_a_dotenv(tmp_path: Path) -> None:
    client = tmp_path / "api_client.py"
    client.write_text("import os\n", encoding="utf-8")
    example = tmp_path / ".env.example"
    example.write_text(f"ACME_BASE_URL=https://api.acme.test\nACME_API_KEY={_token()}\n", encoding="utf-8")

    assert [(f.path, f.line) for f in scan_output_dir(client)] == [(example, 2)]


def test_dotenv_quotes_and_trailing_comments_are_parsed(tmp_path: Path) -> None:
    double, single, bare, hashed, spaced = (_token() for _ in range(5))
    (tmp_path / ".env").write_text(
        f'ACME_API_KEY="{double}" # captured at login\n'
        f"ACME_SESSION='{single}' # cookie\n"
        f"ACME_TOKEN={bare} # from the response\n"
        f"ACME_SIGNATURE=ab#{hashed}\n"
        f'export ACME_CSRF = "{spaced}"\n',
        encoding="utf-8",
    )
    client = tmp_path / "api_client.py"
    client.write_text("import os\n", encoding="utf-8")
    notes = tmp_path / "NOTES.md"
    notes.write_text(f"{double}\n{single}\n{bare}\nab#{hashed}\n{spaced}\n", encoding="utf-8")

    assert [f.line for f in scan_output_dir(client)] == [1, 2, 3, 4, 5]


def test_a_token_in_a_url_fragment_is_caught(tmp_path: Path) -> None:
    token = _token()
    url = f"https://app.acme.test/callback#state=x&access_token={token}"
    (tmp_path / ".env").write_text(f"ACME_CALLBACK={url}\n", encoding="utf-8")
    client = tmp_path / "api_client.py"
    client.write_text("import os\n", encoding="utf-8")
    (tmp_path / "NOTES.md").write_text(f"callback: {url}\n", encoding="utf-8")
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "flow.md").write_text(f"Open {url} to sign in.\n", encoding="utf-8")

    assert [(f.path.name, f.reason) for f in scan_output_dir(client)] == [
        ("NOTES.md", "value from .env (ACME_CALLBACK)"),
        ("flow.md", "value from .env (ACME_CALLBACK)"),
    ]
    (tmp_path / ".env").unlink()
    assert [(f.path.name, f.reason) for f in scan_output_dir(client)] == [
        ("NOTES.md", "URL with credentials"),
        ("flow.md", "URL with credentials"),
    ]


@pytest.mark.parametrize("separator", ["?", "#"])
@pytest.mark.parametrize("name", ["access_%74oken", "%61ccess_token", "%61ccess%5F%74oken", "access+token"])
def test_url_encoded_credential_names_are_scanned(tmp_path: Path, separator: str, name: str) -> None:
    client = tmp_path / "api_client.py"
    client.write_text(f'URL = "https://api.acme.test/items{separator}{name}={FAKE_SESSION}"\n', encoding="utf-8")

    findings = scan_output_dir(client)

    assert [(finding.line, finding.reason) for finding in findings] == [(1, "URL with credentials")]
    assert FAKE_SESSION not in format_findings(findings)


@pytest.mark.parametrize("separator", ["?", "#"])
def test_url_encoded_credential_names_are_masked_in_reports(tmp_path: Path, separator: str) -> None:
    url = f"https://api.acme.test/items{separator}search=jobs&access_%74oken={FAKE_SESSION}&access_%74oken={FAKE_SESSION}"
    raw = {"outcome": "ok", "endpoints": [{"url": url}], "notes": [f"The response used {FAKE_SESSION}"]}
    path = tmp_path / "report.json"
    path.write_text(json.dumps(raw), encoding="utf-8")

    masked = without_secrets(raw, tmp_path)
    report, warnings = read_report(path, tmp_path)

    expected = url.replace(FAKE_SESSION, "***")
    assert masked["endpoints"][0]["url"] == expected
    assert report is not None and report["endpoints"][0]["url"] == expected
    assert FAKE_SESSION not in json.dumps(masked)
    assert FAKE_SESSION not in json.dumps(report)
    assert warnings == []


@pytest.mark.parametrize("query", ["business_%69d=123456789", "access_%74oken=your-token-here"])
def test_url_encoded_names_keep_non_credentials_and_placeholders_clean(tmp_path: Path, query: str) -> None:
    client = tmp_path / "api_client.py"
    client.write_text(f'URL = "https://api.acme.test/items?{query}"\n', encoding="utf-8")

    assert scan_output_dir(client) == []


@pytest.mark.parametrize(
    "line",
    [
        'a = "Bearer YOUR_ACCESS_TOKEN_HERE"; b = "Bearer {}"',
        'api_key = "your_acme_api_key_goes_here"; secret_key = "{}"',
        'cookie = f"acme_session={{sid}}; acme_csrf={}"',
    ],
)
def test_every_match_on_a_line_is_checked(tmp_path: Path, line: str) -> None:
    client = tmp_path / "api_client.py"
    client.write_text(line.format(_token()) + "\n", encoding="utf-8")

    assert [f.line for f in scan_output_dir(client)] == [1]


def test_only_credential_values_from_dotenv_are_tracked(tmp_path: Path) -> None:
    session, signature = _token(), _token()
    signed = f"https://cdn.acme.test/export.csv?X-Amz-Signature={signature}"
    (tmp_path / ".env").write_text(
        "ACME_ENV=production\n"
        "ACME_LOCALE=fr-FR-paris\n"
        "ACME_USER_AGENT=Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)\n"
        f"ACME_SESSION_ID={session}\n"
        f"ACME_EXPORT_URL={signed}\n",
        encoding="utf-8",
    )
    client = tmp_path / "api_client.py"
    client.write_text(
        'ENV = "production"\nLOCALE = "fr-FR-paris"\nUA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"\n',
        encoding="utf-8",
    )
    assert scan_output_dir(client) == []

    notes = tmp_path / "NOTES.md"
    notes.write_text(f"export: {signed}\nsession {session}\n", encoding="utf-8")
    assert [(f.line, f.reason) for f in scan_output_dir(client)] == [
        (1, "value from .env (ACME_EXPORT_URL)"),
        (2, "value from .env (ACME_SESSION_ID)"),
    ]


@pytest.mark.parametrize(
    "line",
    [
        'OPENAI_KEY = "sk-proj-your-api-key-goes-here"',
        'GH = "ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"',
        'AWS = "AKIAIOSFODNN7EXAMPLE"',
        '"access_token": "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCIsImtpZCI6ImVxSFFLR3duR3..."',
        'acme_password = "changeme-changeme-changeme"',
        'recaptcha_token = "valid-recaptcha-token-here"',
        'acme_api_key = "<paste the key from the dashboard>"',
        'SESSION_COOKIE = "\u2039secret:123456\u203a"',
        "curl 'https://api.example.com/v1/items?api_key={}'",
    ],
)
def test_placeholder_formats_are_not_findings(tmp_path: Path, line: str) -> None:
    client = tmp_path / "api_client.py"
    client.write_text(line.format(_token()) + "\n", encoding="utf-8")

    assert scan_output_dir(client) == []


def test_a_placeholder_word_inside_a_real_value_does_not_hide_it(tmp_path: Path) -> None:
    key = "Example" + _token()
    sync = f"https://api.todoist.com/sync/v9?sig={_token()}"
    (tmp_path / ".env").write_text(f"ACME_API_KEY={key}\nACME_SYNC_URL={sync}\n", encoding="utf-8")
    client = tmp_path / "api_client.py"
    client.write_text("import os\n", encoding="utf-8")
    (tmp_path / "NOTES.md").write_text(f"{key}\n{sync}\n", encoding="utf-8")

    assert [f.reason for f in scan_output_dir(client)] == ["value from .env (ACME_API_KEY)", "value from .env (ACME_SYNC_URL)"]


@pytest.mark.parametrize("example", sorted(p.name for p in EXAMPLES.iterdir() if p.is_dir()))
def test_the_repository_examples_scan_clean(example: str) -> None:
    assert scan_output_dir(EXAMPLES / example / "api_client.py") == []


def _oversized(client: Path) -> None:
    client.write_text("x = 1\n" * (2 * 1024 * 1024 // 6 + 1), encoding="utf-8")


def _binary(client: Path) -> None:
    client.write_bytes(b"\x00\x01" + FAKE_GH_TOKEN.encode("ascii"))


def _unreadable(client: Path) -> None:
    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("file modes do not stop this user reading")
    client.chmod(0)


def _linked(client: Path) -> None:
    target = client.parent.parent / "elsewhere.py"
    target.write_text("x = 1\n", encoding="utf-8")
    client.unlink()
    _symlink_or_skip(client, target)


def _in_linked_folder(client: Path) -> None:
    real = client.parent.parent / "real"
    client.parent.rename(real)
    _symlink_or_skip(client.parent, real)


@pytest.mark.parametrize(
    ("spoil", "reason"),
    [
        (_oversized, "over 2 MiB"),
        (_binary, "binary"),
        (_unreadable, "unreadable"),
        (_linked, "not a regular file"),
        (_in_linked_folder, "its folder is a link"),
    ],
)
def test_a_client_that_cannot_be_scanned_fails_the_scan(tmp_path: Path, spoil, reason: str) -> None:
    client = _write_clean_client(tmp_path / "scripts" / "r1")
    spoil(client)

    for payload in _payloads(client):
        assert payload["status"] == "error"
        assert payload["error_kind"] == "secret_in_output"
        assert payload["error"] == f"could not scan {client} for hardcoded secrets ({reason})"


def test_a_client_that_is_not_utf8_is_still_scanned(tmp_path: Path) -> None:
    client = _write_clean_client(tmp_path / "scripts" / "r1")
    client.write_bytes(f'# caf\xe9\nGH = "{FAKE_GH_TOKEN}"\n'.encode("latin-1"))

    assert [(f.line, f.reason) for f in scan_output_dir(client)] == [(2, "GitHub token")]


def test_a_missing_client_is_an_engine_failure_before_any_scan(tmp_path: Path) -> None:
    for payload in _payloads(tmp_path / "scripts" / "r1" / "api_client.py"):
        assert payload["error_kind"] == "engine_failure"


@pytest.mark.parametrize("flag", ["--json", "--json-stream"])
@pytest.mark.parametrize(
    ("command", "args", "target", "result"),
    [
        (agent, ["-p", "capture acme"], "reverse_api.cli.runs.run_agent_capture", {"run_id": "r1", "mode": "auto"}),
        (engineer, ["r1"], "reverse_api.cli.runs.run_engineer", {}),
    ],
)
def test_the_cli_fails_a_run_whose_client_leaks_a_secret(tmp_path: Path, flag: str, command, args, target, result) -> None:
    client = _write_clean_client(tmp_path / "scripts" / "r1")
    client.write_text(f'import os\nAPI_KEY = "{FAKE_SESSION}"\n', encoding="utf-8")

    with patch(target, return_value={**result, "script_path": str(client), "usage": {}}):
        run = CliRunner().invoke(command, [*args, flag])

    assert run.exit_code == 1, run.output
    payload = json.loads(run.stdout.strip().splitlines()[-1])
    assert payload["status"] == "error"
    assert payload["error_kind"] == "secret_in_output"
    assert payload["error"] == f"possible hardcoded secret in {client}:2 (value from .env (ACME_API_KEY))"
    assert FAKE_SESSION not in run.output


def test_a_literal_found_in_a_file_is_masked_in_its_name(tmp_path: Path) -> None:
    token = _token()
    client = tmp_path / "api_client.py"
    client.write_text("import os\n", encoding="utf-8")
    (tmp_path / f"notes-{token}.md").write_text(f'ACME_API_KEY="{token}"\n', encoding="utf-8")

    for payload in _payloads(client):
        assert payload["error_kind"] == "secret_in_output"
        assert token not in json.dumps(payload)


def test_names_are_masked_once_per_scan_when_every_line_matches(tmp_path: Path) -> None:
    def timed(lines: int) -> float:
        folder = tmp_path / str(lines)
        folder.mkdir()
        first = fake_secret("first") + fake_secret("_")
        others = "".join(f"ACME_K{i}TOKEN={fake_secret('k')}\n" for i in range(lines))
        (folder / ".env").write_text(f"ACME_FIRST_TOKEN={first}\n{others}", encoding="utf-8")
        client = folder / "api_client.py"
        client.write_text(f"{first}\n" * lines, encoding="utf-8")
        # The best of three: a busy runner slows one scan, not the shape of the curve.
        best = float("inf")
        for _ in range(3):
            started = clock()
            assert len(scan_output_dir(client)) == lines
            best = min(best, clock() - started)
        return best

    small, large = timed(2000), timed(8000)
    assert large < max(small * 8, 0.05)  # four times the lines; masking each line anew would take sixteen times as long


@pytest.mark.parametrize(
    "line",
    [
        """HEADERS = {"Authorization": f"Bearer {os.environ.get('ACME_TOKEN')}"}""",
        """headers["Authorization"] = f"Bearer {self.session.tokens['access_token']}" """,
        """auth = `Bearer ${process.env.ACME_TOKEN ?? ""}`""",
        """auth = "Bearer #{ENV.fetch('ACME_TOKEN')}" """,
    ],
)
def test_interpolation_right_after_bearer_is_not_a_finding(tmp_path: Path, line: str) -> None:
    client = tmp_path / "api_client.py"
    client.write_text(line + "\n", encoding="utf-8")

    assert scan_output_dir(client) == []


def test_a_credential_word_counts_only_as_a_whole_part_of_a_name(tmp_path: Path) -> None:
    client = tmp_path / "api_client.py"
    client.write_text('ORDERS = "https://acme.test/orders?business_id=123456789"\n', encoding="utf-8")

    assert scan_output_dir(client) == []


def test_an_empty_env_example_entry_with_a_comment_is_not_a_finding(tmp_path: Path) -> None:
    client = tmp_path / "api_client.py"
    client.write_text("import os\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text("ACME_TOKEN= # optional\nACME_SESSION=   # from the login cookie\n", encoding="utf-8")

    assert scan_output_dir(client) == []


def test_an_ellipsis_in_another_parameter_does_not_hide_a_credential(tmp_path: Path) -> None:
    url = f"https://api.acme.test/v1/items?api_key={fake_secret('abcd')}&search=..."
    (tmp_path / ".env").write_text(f"ACME_SEARCH_URL={url}\n", encoding="utf-8")
    client = tmp_path / "api_client.py"
    client.write_text("import os\n", encoding="utf-8")
    (tmp_path / "NOTES.md").write_text(f"{url}\n", encoding="utf-8")

    assert [f.reason for f in scan_output_dir(client)] == ["value from .env (ACME_SEARCH_URL)"]


def test_a_directory_is_scanned_alone(tmp_path: Path) -> None:
    assert scan_output_dir(EXAMPLES / "apple") == []

    own, sibling = tmp_path / "own", tmp_path / "sibling"
    own.mkdir()
    sibling.mkdir()
    (own / "api_client.py").write_text("import os\n", encoding="utf-8")
    (sibling / "api_client.py").write_text(f'GH = "{FAKE_GH_TOKEN}"\n', encoding="utf-8")
    assert scan_output_dir(own) == []

    (own / "notes.md").write_text(f"{FAKE_GH_TOKEN}\n", encoding="utf-8")
    assert [(f.path.name, f.line) for f in scan_output_dir(own)] == [("notes.md", 1)]


def _base32_token() -> str:
    return "B" + base64.b32encode(secrets.token_bytes(15)).decode("ascii")


@pytest.mark.parametrize("name", ["ACME_CF_CLEARANCE", "ACME_DATADOME", "ACME__CF_BM", "ACME_ABCK"])
def test_a_captured_anti_bot_cookie_in_dotenv_is_tracked(tmp_path: Path, name: str) -> None:
    value = fake_secret("cf")
    (tmp_path / ".env").write_text(f"{name}={value}\n", encoding="utf-8")
    client = tmp_path / "api_client.py"
    client.write_text(f'session.cookies.set("cf_clearance", "{value}")\n', encoding="utf-8")

    assert [f.reason for f in scan_output_dir(client)] == [f"value from .env ({name})"]


@pytest.mark.parametrize(
    "line",
    [
        f'api_key = "{base64.b64encode(secrets.token_bytes(32)).decode("ascii")}"',
        f'COOKIE = "session={fake_secret("s3ss")}"',
        f'"Authorization": "Bearer {_base32_token()}"',
        f'HEADERS = {{"Cookie": "a={secrets.token_hex(1050)}; b={secrets.token_hex(1050)}"}}',
        f"curl -H 'Authorization: Bearer {fake_secret('AAAA')}%3D{fake_secret('Zq')}'",
    ],
    ids=["base64 padding", "16-character cookie", "uppercase bearer", "long cookies", "URL-encoded bearer"],
)
def test_a_hardcoded_credential_of_any_shape_is_caught(tmp_path: Path, line: str) -> None:
    client = tmp_path / "api_client.py"
    client.write_text(line + "\n", encoding="utf-8")

    assert [f.line for f in scan_output_dir(client)] == [1]


def test_a_signed_url_with_an_uppercase_signature_is_tracked(tmp_path: Path) -> None:
    url = f"https://cdn.acme.test/export.csv?Expires=1700000000&Signature={_base32_token()}"
    (tmp_path / ".env").write_text(f"ACME_EXPORT_URL={url}\n", encoding="utf-8")
    client = tmp_path / "api_client.py"
    client.write_text("import os\n", encoding="utf-8")
    (tmp_path / "NOTES.md").write_text(f"{url}\n", encoding="utf-8")

    assert [f.reason for f in scan_output_dir(client)] == ["value from .env (ACME_EXPORT_URL)"]


@pytest.mark.parametrize(
    "line",
    [
        'req.Header.Set("X-Api-Key", "{}")',
        '    .header("X-Api-Key", "{}")',
        'client.DefaultRequestHeaders.Add("X-Api-Key", "{}");',
        'headers.append("X-CSRF-Token", "{}");',
        "session.cookies.set('sessionid', '{}')",
        'req.Header.Set("Authorization", "Basic {}")',
        'req.Header.Set("Cookie", "theme=dark; acme_session={}")',
        'API_KEY = os.environ.get("ACME_API_KEY", "{}")',
        'request.header("Accept", "application/json").header("X-Api-Key", "{}")',
        "curl_setopt($ch, CURLOPT_HTTPHEADER, ['Accept: application/json', 'X-Api-Key: {}']);",
        'headers = curl_slist_append(headers, "X-Api-Key: {}");',
        'curl_easy_setopt(curl, CURLOPT_COOKIE, "acme_session={}");',
        "curl -H 'X-Api-Key: {}' https://api.acme.test/v1/items",
        'headers = {{"X-Session-Id": "{}"}}',
    ],
    ids=[
        "Go header", "Java header", "C# header", "JavaScript header", "Python cookie", "basic auth", "cookie header",
        "environment fallback", "second call", "PHP header list", "C header list", "C cookie", "curl command", "hyphenated id",
    ],
)
def test_a_credential_passed_to_a_call_or_in_a_header_line_is_caught(tmp_path: Path, line: str) -> None:
    client = tmp_path / "api_client.go"
    token = _token() + "9a"
    client.write_text(line.format(token) + "\n", encoding="utf-8")

    findings = scan_output_dir(client)
    assert [(f.line, f.reason) for f in findings] == [(1, "hardcoded credential literal")]
    assert token not in format_findings(findings)


@pytest.mark.parametrize(
    "line",
    [
        'req.Header.Set("X-Api-Key", os.Getenv("ACME_API_KEY"))',
        'req.Header.Set("X-Api-Key", "YOUR_ACME_API_KEY_12345")',
        'request.Headers.Add("X-Api-Key", $"{prefix}{apiKey}");',
        'api_key = first_env("ACME_API_KEY", "ACME_LEGACY_API_KEY_2")',
        'token = pick("access_token", "authentication_access_token")',
        'FIELDS = ["session_token", "refresh_token_expires_at_v2"]',
        """curl_setopt($ch, CURLOPT_HTTPHEADER, ['X-Api-Key: ' . $apiKey, "Cookie: acme_session={$session}"]);""",
        'curl_easy_setopt(curl, CURLOPT_COOKIEFILE, "acme_cookie_jar_2026.txt");',
        'snprintf(header, sizeof(header), "X-Api-Key: %s", api_key);',
        "curl -H 'X-Api-Key: $ACME_API_KEY' https://api.acme.test/v1/items",
        'raise ValueError("Session: expired, sign in again and update ACME_SESSION_COOKIE in .env")',
        'cache.get("session:user:12345678901234567890abc")',
        'headers.set("Set-Cookie", "theme=dark; Max-Age=31536000")',
    ],
)
def test_calls_and_header_lines_without_a_literal_credential_are_not_findings(tmp_path: Path, line: str) -> None:
    client = tmp_path / "api_client.go"
    client.write_text(line + "\n", encoding="utf-8")

    assert scan_output_dir(client) == []


@pytest.mark.parametrize("unit", ['("a-', "a-", '("token", ', '"token: ', "CURLOPT_", r'\"', r'\\"'])
def test_a_long_line_of_partial_calls_and_headers_scans_in_linear_time(tmp_path: Path, unit: str) -> None:
    client = tmp_path / "api_client.js"
    client.write_text(unit * (256 * 1024 // len(unit)), encoding="utf-8")
    started = clock()
    assert scan_output_dir(client) == []
    assert clock() - started < 3


@pytest.mark.parametrize(
    "line",
    [
        r'headers = {{"Cookie": "theme=\"dark\"; acme_session={}"}}',
        r'headers = {{"Cookie": "acme_session=\"{}\""}}',
        r'req.Header.Set("Cookie", "theme=\"dark\"; acme_session={}")',
        r'curl_easy_setopt(curl, CURLOPT_COOKIE, "theme=\"dark\"; acme_session={}");',
        r'headers = curl_slist_append(headers, "Cookie: theme=\"dark\"; acme_session=\"{}\"");',
        r'headers = {{"Authorization": "OAuth oauth_token=\"{}\""}}',
        r'req.Header.Set("Authorization", "Digest username=\"alice\", response=\"{}\"")',
        r'headers = curl_slist_append(headers, "Authorization: OAuth oauth_consumer_key=\"ck\",oauth_token=\"{}\"");',
        r'API_KEY = "\"{}\""',
        r'headers = {{"X-Path": "C:\\temp\\", "X-Api-Key": "{}"}}',
        r'cmd = "curl -H \"Cookie: acme_session={}\" https://api.acme.test"',
    ],
    ids=[
        "cookie after escaped quote",
        "escaped quoted cookie value",
        "Go header escaped cookie",
        "C CURLOPT_COOKIE escaped",
        "C header list escaped cookie",
        "OAuth escaped quotes",
        "Digest escaped quotes",
        "comma-separated OAuth escaped",
        "escaped quoted API key",
        "escaped backslash before next key",
        "nested escaped curl cookie",
    ],
)
def test_escaped_quotes_do_not_hide_hardcoded_credentials(tmp_path: Path, line: str) -> None:
    client = tmp_path / "api_client.py"
    token = _token() + "9a"
    client.write_text(line.format(token) + "\n", encoding="utf-8")

    findings = scan_output_dir(client)
    assert [(f.line, f.reason) for f in findings] == [(1, "hardcoded credential literal")]
    assert token not in format_findings(findings)


@pytest.mark.parametrize(
    "line",
    [
        """headers = {'Cookie': 'theme="abcdef"'}""",
        r'headers = {"Cookie": "theme=\"dark\""}',
        r'headers = {"Cookie": "acme_session=\"YOUR_SESSION_HERE\""}',
        r'headers = {"Cookie": "acme_session=\"{sid}\""}',
        r'headers = {"Authorization": "Digest realm=\"api.acme.test\", username=\"{user}\", response=\"{resp}\""}',
        """headers = {'Authorization': 'Digest realm="api.acme.test", response="{resp}"'}""",
    ],
)
def test_short_or_interpolated_quoted_values_are_not_findings(tmp_path: Path, line: str) -> None:
    client = tmp_path / "api_client.py"
    client.write_text(line + "\n", encoding="utf-8")

    assert scan_output_dir(client) == []


@pytest.mark.parametrize(
    "line",
    [
        'headers = {{"Cookie": "acme_session=\\"{}\\""}}',
        "headers = {{'Cookie': 'acme_session=\"{}\"'}}",
        'cmd = "curl -H \\"Cookie: acme_session={}\\" https://api.acme.test"',
    ],
    ids=["escaped quoted cookie", "raw quoted cookie", "nested escaped curl cookie"],
)
def test_quoted_secret_literal_is_masked_in_filename(tmp_path: Path, line: str) -> None:
    token = fake_secret("s3ss")
    client = tmp_path / "api_client.py"
    client.write_text("import os\n", encoding="utf-8")
    (tmp_path / f"notes-{token}.py").write_text(line.format(token) + "\n", encoding="utf-8")

    findings = scan_output_dir(client)
    assert len(findings) == 1
    assert token not in str(findings[0].path)
    assert token not in format_findings(findings)
