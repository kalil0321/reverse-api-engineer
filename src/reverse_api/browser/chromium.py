"""The capture browser of a machine without Chrome: Playwright's Chromium, from the optional [manual] extra."""

from __future__ import annotations

import threading
from pathlib import Path

from playwright.sync_api import BrowserContext, sync_playwright
from playwright_stealth import Stealth

from .stealth import STEALTH_JS


def _wait(context: BrowserContext, stop: threading.Event) -> None:
    """Until every tab is closed, or ``stop`` is set."""
    while context.pages and not stop.is_set():
        try:
            context.pages[-1].wait_for_timeout(100)
        except Exception:  # this tab was closed: the others go on
            if context.browser is None or not context.browser.is_connected():
                return


def record(start_url: str | None, har: Path, stop: threading.Event) -> bool:
    """Whether it ended by ``stop``."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=False,
            args=["--start-maximized", "--disable-blink-features=AutomationControlled"],
            ignore_default_args=["--enable-automation", "--force-color-profile=srgb"],
        )
        context = browser.new_context(record_har_path=str(har), record_har_content="embed", no_viewport=True, color_scheme="null")
        Stealth().apply_stealth_sync(context)
        context.add_init_script(STEALTH_JS)
        page = context.new_page()
        try:
            page.goto(start_url or "https://www.google.com", wait_until="commit")
        except Exception:
            pass  # the page is slow or down, or the user already left it: the browser is theirs from here
        _wait(context, stop)
        stopped = stop.is_set() and bool(context.pages)
        context.close()
    return stopped
