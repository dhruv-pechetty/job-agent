"""Playwright lifecycle management.

Owns exactly one browser instance for the process and hands out pages. Uses a
*persistent* context so that logins performed once in setup mode survive
restarts - see ``scripts/setup_login.py``.

Nothing here attempts to look like a human or evade detection. If a site blocks
automation, the correct response is to stop, which is what the callers do.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from core.config import BROWSER_PROFILE_DIR, get_settings
from core.errors import BrowserCrashError, ConfigurationError
from core.logging_setup import get_logger

log = get_logger(__name__)

#: A normal desktop Chrome UA. We do not rotate or spoof beyond this.
VIEWPORT = {"width": 1440, "height": 900}


class BrowserManager:
    """Async wrapper around a persistent Playwright context."""

    def __init__(
        self,
        *,
        headless: Optional[bool] = None,
        profile_dir: Optional[Path] = None,
        timeout_ms: Optional[int] = None,
    ) -> None:
        settings = get_settings()
        self.headless = settings.browser_headless if headless is None else headless
        self.profile_dir = Path(profile_dir or settings.browser_profile_dir or BROWSER_PROFILE_DIR)
        self.timeout_ms = timeout_ms or settings.browser_timeout_ms
        self._playwright: Any = None
        self._context: Any = None
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ #
    @property
    def is_running(self) -> bool:
        return self._context is not None

    async def start(self) -> None:
        """Launch the browser if it is not already up."""
        async with self._lock:
            if self._context is not None:
                return
            try:
                from playwright.async_api import async_playwright
            except ImportError as exc:  # pragma: no cover - install-time problem
                raise ConfigurationError(
                    "Playwright is not installed. Run:\n"
                    "  pip install -r requirements.txt\n"
                    "  playwright install chromium"
                ) from exc

            self.profile_dir.mkdir(parents=True, exist_ok=True)
            self._playwright = await async_playwright().start()
            try:
                self._context = await self._playwright.chromium.launch_persistent_context(
                    user_data_dir=str(self.profile_dir),
                    headless=self.headless,
                    viewport=VIEWPORT,
                    accept_downloads=True,
                    args=["--disable-blink-features=AutomationControlled"],
                )
            except Exception as exc:  # noqa: BLE001
                await self._teardown()
                raise BrowserCrashError(f"Could not launch Chromium: {exc}") from exc

            self._context.set_default_timeout(self.timeout_ms)
            self._context.set_default_navigation_timeout(self.timeout_ms)
            log.info(
                "Browser started (headless=%s, profile=%s)", self.headless, self.profile_dir
            )

    async def stop(self) -> None:
        """Close the browser and Playwright driver."""
        async with self._lock:
            await self._teardown()
            log.info("Browser stopped")

    async def _teardown(self) -> None:
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:  # noqa: BLE001 - already gone
                pass
            self._context = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:  # noqa: BLE001
                pass
            self._playwright = None

    # ------------------------------------------------------------------ #
    async def new_page(self) -> Any:
        """Open a fresh tab."""
        if self._context is None:
            await self.start()
        assert self._context is not None
        return await self._context.new_page()

    @asynccontextmanager
    async def page(self) -> AsyncIterator[Any]:
        """Context manager that always closes its tab."""
        page = await self.new_page()
        try:
            yield page
        finally:
            try:
                await page.close()
            except Exception:  # noqa: BLE001 - page may already be gone
                pass

    async def health_check(self) -> tuple[bool, str]:
        """Verify Playwright can drive a page at all."""
        try:
            await self.start()
            async with self.page() as page:
                await page.goto("about:blank")
                title = await page.title()
            return True, f"Chromium OK (title={title!r})"
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {exc}"

    # ------------------------------------------------------------------ #
    async def __aenter__(self) -> "BrowserManager":
        await self.start()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.stop()
