"""Tests for shared provider retry, Retry-After parsing, and configurable session timeouts (#192)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any

import pytest

from reverse_api.provider_retry import (
    DEFAULT_RETRY_ATTEMPTS,
    DEFAULT_SESSION_TIMEOUT,
    RETRY_ATTEMPTS_ENV,
    SESSION_TIMEOUT_ENV,
    ProviderRetryError,
    compute_backoff,
    extract_transient_error,
    format_elapsed,
    format_provider_failure,
    is_transient_status,
    parse_retry_after,
    provider_retry_attempts,
    retry_provider_call,
    session_timeout,
)


class _FakeResponse:
    def __init__(self, status_code: int, headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self.headers = headers or {}


class _FakeApiError(Exception):
    def __init__(self, message: str, *, status_code: int | None = None, response: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response = response


class TestSessionTimeout:
    def test_default_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(SESSION_TIMEOUT_ENV, raising=False)
        assert session_timeout() == DEFAULT_SESSION_TIMEOUT

    def test_custom_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(SESSION_TIMEOUT_ENV, "120")
        assert session_timeout() == 120.0

    @pytest.mark.parametrize("bad", ["", "0", "-5", "abc", "nan", "inf"])
    def test_invalid_env_falls_back(self, monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
        monkeypatch.setenv(SESSION_TIMEOUT_ENV, bad)
        assert session_timeout(45.0) == 45.0


class TestRetryAttemptsEnv:
    def test_default_and_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(RETRY_ATTEMPTS_ENV, raising=False)
        assert provider_retry_attempts() == DEFAULT_RETRY_ATTEMPTS
        monkeypatch.setenv(RETRY_ATTEMPTS_ENV, "5")
        assert provider_retry_attempts() == 5

    @pytest.mark.parametrize("bad", ["", "0", "-1", "nope"])
    def test_invalid_falls_back(self, monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
        monkeypatch.setenv(RETRY_ATTEMPTS_ENV, bad)
        assert provider_retry_attempts(4) == 4


class TestTransientClassification:
    @pytest.mark.parametrize("status", [408, 425, 429, 500, 502, 503, 504])
    def test_transient_statuses(self, status: int) -> None:
        assert is_transient_status(status) is True

    @pytest.mark.parametrize("status", [200, 400, 401, 403, 404, 422])
    def test_non_transient_statuses(self, status: int) -> None:
        assert is_transient_status(status) is False

    def test_parse_retry_after_seconds_and_cap(self) -> None:
        assert parse_retry_after("5") == 5.0
        assert parse_retry_after("999", max_delay=30.0) == 30.0
        assert parse_retry_after("-3") == 0.0
        assert parse_retry_after("not-a-date") is None

    def test_parse_retry_after_http_date(self) -> None:
        future = datetime.now(UTC) + timedelta(seconds=12)
        delay = parse_retry_after(format_datetime(future, usegmt=True), max_delay=30.0)
        assert delay is not None
        assert 5.0 <= delay <= 15.0

    def test_extract_from_status_and_headers(self) -> None:
        resp = _FakeResponse(429, {"Retry-After": "7"})
        err = _FakeApiError("rate limited", response=resp)
        assert extract_transient_error(err) == (429, 7.0)

    def test_extract_ignores_non_transient(self) -> None:
        err = _FakeApiError("unauthorized", status_code=401)
        assert extract_transient_error(err) is None

    def test_extract_from_message_text(self) -> None:
        err = RuntimeError("HTTP 429 Too Many Requests; Retry-After: 4")
        assert extract_transient_error(err) == (429, 4.0)

    def test_compute_backoff_honors_retry_after(self) -> None:
        assert compute_backoff(0, retry_after=9.0, max_delay=30.0) == 9.0
        assert compute_backoff(0, retry_after=120.0, max_delay=30.0) == 30.0
        jittered = compute_backoff(1, retry_after=None, base_delay=1.0, max_delay=30.0)
        assert 1.6 <= jittered <= 2.4


class TestRetryProviderCall:
    async def test_succeeds_after_transient_429(self) -> None:
        calls = 0
        sleeps: list[float] = []
        notices: list[tuple[int, int, int, float]] = []

        async def flaky() -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise _FakeApiError("rate limited", response=_FakeResponse(429, {"Retry-After": "5"}))
            return "ok"

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        result = await retry_provider_call(
            flaky,
            max_attempts=3,
            on_retry=lambda a, m, s, d: notices.append((a, m, s, d)),
            sleep=fake_sleep,
        )
        assert result == "ok"
        assert calls == 2
        assert sleeps == [5.0]
        assert notices == [(1, 3, 429, 5.0)]

    async def test_exhausted_raises_with_attempts_and_elapsed(self) -> None:
        sleeps: list[float] = []

        async def always_503() -> str:
            raise _FakeApiError("upstream unavailable", status_code=503)

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        with pytest.raises(ProviderRetryError) as exc_info:
            await retry_provider_call(always_503, max_attempts=3, sleep=fake_sleep)

        err = exc_info.value
        assert err.status_code == 503
        assert err.attempts == 3
        assert len(sleeps) == 2
        assert "provider 503 after 3 attempts" in str(err)
        assert "s)" in str(err)

    async def test_non_transient_error_not_retried(self) -> None:
        calls = 0

        async def bad_auth() -> str:
            nonlocal calls
            calls += 1
            raise _FakeApiError("invalid key", status_code=401)

        with pytest.raises(_FakeApiError):
            await retry_provider_call(bad_auth, max_attempts=3)
        assert calls == 1

    def test_format_helpers(self) -> None:
        assert format_elapsed(41.2) == "41 s"
        assert format_provider_failure(429, 2, 41.0) == "provider 429 after 2 attempts (41 s)"
        assert format_provider_failure(503, 1, 0.2, "down") == "provider 503 after 1 attempt (0 s): down"
