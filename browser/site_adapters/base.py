"""Adapter interface.

An adapter's job is narrow: recognise its own pages, get the application form
on screen, and tell the worker about any site-specific quirks. Field discovery,
filling and submission stay in :mod:`browser.playwright_worker` so behaviour is
consistent everywhere.
"""

from __future__ import annotations

import asyncio
from typing import Any, List

from core.logging_setup import get_logger

log = get_logger(__name__)


class SiteAdapter:
    """Base adapter. Subclasses override only what differs."""

    #: Human-readable name, recorded on the job row.
    name: str = "generic"

    #: Selectors that reveal the application form when clicked.
    apply_button_selectors: List[str] = [
        "a:has-text('Apply for this job')",
        "button:has-text('Apply for this job')",
        "a:has-text('Apply Now')",
        "button:has-text('Apply Now')",
        "a:has-text('Apply')",
        "button:has-text('Apply')",
        "#apply-button",
        "[data-testid*='apply' i]",
    ]

    #: True when the site is a multi-step wizard rather than one long form.
    multi_step: bool = False

    # ------------------------------------------------------------------ #
    @classmethod
    def matches(cls, url: str, page_html: str = "") -> bool:  # pragma: no cover - overridden
        """Whether this adapter handles the given URL/page."""
        return False

    # ------------------------------------------------------------------ #
    async def open_application_form(self, worker: Any) -> bool:
        """Get from a job posting to the application form.

        Returns ``True`` when a form is on screen. The default implementation
        looks for an obvious Apply control and clicks it; if fields are already
        present it does nothing.
        """
        existing = await worker.discover()
        if _has_real_form(existing):
            log.info("[%s] Application form already present", self.name)
            return True

        for selector in self.apply_button_selectors:
            try:
                locator = worker.page.locator(selector).first
                if await locator.count() == 0 or not await locator.is_visible():
                    continue
                log.info("[%s] Clicking apply control: %s", self.name, selector)
                await locator.click(timeout=worker.timeout_ms)
                await worker.settle()
                await worker.guard()
                if _has_real_form(await worker.discover()):
                    return True
            except Exception as exc:  # noqa: BLE001 - try the next selector
                log.debug("[%s] Apply selector %s failed: %s", self.name, selector, exc)
                continue

        return _has_real_form(await worker.discover())

    # ------------------------------------------------------------------ #
    async def advance_step(self, worker: Any) -> bool:
        """Move a multi-step form to its next page.

        Returns ``True`` if we advanced. Only called when :attr:`multi_step`.
        """
        for selector in (
            "button:has-text('Save and Continue')",
            "button:has-text('Continue')",
            "button:has-text('Next')",
            "[data-automation-id='bottom-navigation-next-button']",
        ):
            try:
                locator = worker.page.locator(selector).first
                if await locator.count() and await locator.is_visible() and await locator.is_enabled():
                    await locator.click(timeout=worker.timeout_ms)
                    await worker.settle()
                    await worker.guard()
                    log.info("[%s] Advanced to next step via %s", self.name, selector)
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    async def before_fill(self, worker: Any) -> None:
        """Hook for site-specific setup before any field is touched."""
        return None

    async def dismiss_overlays(self, worker: Any) -> None:
        """Close cookie banners and modals that intercept clicks.

        Cookie banners: we choose the most privacy-preserving option available
        and never accept optional tracking.
        """
        for selector in (
            "button:has-text('Reject all')",
            "button:has-text('Decline all')",
            "button:has-text('Only necessary')",
            "button:has-text('Necessary only')",
            "button:has-text('Close')",
            "[aria-label='Close']",
        ):
            try:
                locator = worker.page.locator(selector).first
                if await locator.count() and await locator.is_visible():
                    await locator.click(timeout=5000)
                    await asyncio.sleep(0.4)
                    log.debug("[%s] Dismissed overlay via %s", self.name, selector)
            except Exception:  # noqa: BLE001
                continue


def _has_real_form(fields: List[Any]) -> bool:
    """Whether the discovered fields look like an application, not a search box."""
    if len(fields) < 3:
        return False
    kinds = {f.field_type for f in fields}
    return bool(kinds & {"email", "file", "tel"}) or len(fields) >= 6
