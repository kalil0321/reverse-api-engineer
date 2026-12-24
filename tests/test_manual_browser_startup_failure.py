"""A failed manual-capture start must not leak Playwright's event loop.

ManualBrowser.start() calls sync_playwright().start() and only stops it inside
close() on the happy path. If startup fails first (e.g. a bad URL makes
page.goto raise), Playwright's sync API leaves an asyncio loop running; the
REPL's next prompt then dies forever with "asyncio.run() cannot be called from
a running event loop". start() must stop Playwright before propagating.
"""

from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("playwright")  # ships in the [manual] extra only

from reverse_api.browser.manual import ManualBrowser  # noqa: E402


def _browser(tmp_path):
    return ManualBrowser(run_id="testrun", prompt="grab jobs", output_dir=str(tmp_path))


class TestStartupFailureCleanup:
    def test_playwright_stopped_when_start_raises(self, tmp_path):
        browser = _browser(tmp_path)
        fake_pw = MagicMock()

        with patch("reverse_api.browser.manual.sync_playwright") as sp, patch.object(
            browser, "_start_with_real_chrome", side_effect=RuntimeError("bad URL")
        ):
            sp.return_value.start.return_value = fake_pw
            with pytest.raises(RuntimeError, match="bad URL"):
                browser.start(start_url="https://example.com")

        fake_pw.stop.assert_called_once()
        assert browser._playwright is None


class TestRealChromeTab:
    """Real Chrome browses in the tab it opened: closing that tab first can leave Chrome no window for a new one."""

    def test_the_first_tab_is_reused_and_extra_tabs_closed(self, tmp_path):
        browser = _browser(tmp_path)
        first, extra = MagicMock(), MagicMock()
        context = MagicMock(pages=[first, extra])
        browser._playwright = MagicMock()
        browser._playwright.chromium.launch_persistent_context.return_value = context

        with (
            patch("reverse_api.browser.manual.get_chrome_profile_dir", return_value=tmp_path),
            patch.object(browser, "_browse") as browse,
            patch.object(browser, "close", return_value=browser.har_path),
        ):
            browser._start_with_real_chrome("https://example.com")

        browse.assert_called_once_with(first, "https://example.com")
        first.close.assert_not_called()
        extra.close.assert_called_once()
        context.new_page.assert_not_called()

    def test_a_context_without_tabs_opens_one(self, tmp_path):
        browser = _browser(tmp_path)
        context = MagicMock(pages=[])
        browser._playwright = MagicMock()
        browser._playwright.chromium.launch_persistent_context.return_value = context

        with (
            patch("reverse_api.browser.manual.get_chrome_profile_dir", return_value=tmp_path),
            patch.object(browser, "_browse") as browse,
            patch.object(browser, "close", return_value=browser.har_path),
        ):
            browser._start_with_real_chrome(None)

        browse.assert_called_once_with(context.new_page.return_value, "https://www.google.com")

    def test_a_chrome_launch_failure_falls_back_to_stealth_chromium(self, tmp_path):
        browser = _browser(tmp_path)
        browser._playwright = MagicMock()
        browser._playwright.chromium.launch_persistent_context.side_effect = RuntimeError("channel chrome not installed")

        with patch("reverse_api.browser.manual.get_chrome_profile_dir", return_value=tmp_path), patch.object(
            browser, "_start_with_stealth_chromium", return_value=browser.har_path
        ) as stealth:
            assert browser._start_with_real_chrome("https://example.com") == browser.har_path

        stealth.assert_called_once_with("https://example.com")
        assert browser._using_persistent is False
