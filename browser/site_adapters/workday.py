"""Workday.

The hard one. Workday is a multi-step React wizard that renders its own
controls, keys everything off ``data-automation-id``, and usually requires an
account before the form appears.

We handle what we safely can and stop at anything that needs a human:
account creation and sign-in are never automated (see the Prohibited actions in
the project rules) - the setup-login flow exists for that.
"""

from __future__ import annotations

import re
from typing import List

from core.errors import AuthenticationRequired
from core.logging_setup import get_logger
from browser.site_adapters.base import SiteAdapter, _has_real_form

log = get_logger(__name__)


class WorkdayAdapter(SiteAdapter):
    name = "workday"
    multi_step = True

    apply_button_selectors: List[str] = [
        "[data-automation-id='adventureButton']",
        "a[data-automation-id='applyButton']",
        "button:has-text('Apply')",
        "a:has-text('Apply')",
        "[data-automation-id='applyManually']",
    ]

    URL_PATTERNS = [r"myworkdayjobs\.com", r"wd\d+\.myworkday", r"workday\.com"]
    HTML_MARKERS = ["data-automation-id", "workday", "wd-popup"]

    #: Workday's own signal that we must sign in first.
    SIGNIN_MARKERS = [
        "[data-automation-id='signInLink']",
        "[data-automation-id='createAccountLink']",
        "button:has-text('Create Account')",
    ]

    @classmethod
    def matches(cls, url: str, page_html: str = "") -> bool:
        url_l = (url or "").lower()
        if any(re.search(p, url_l) for p in cls.URL_PATTERNS):
            return True
        html_l = (page_html or "").lower()
        return html_l.count("data-automation-id") > 3

    async def open_application_form(self, worker) -> bool:
        await self.dismiss_overlays(worker)

        # If Workday wants an account, stop. We do not create accounts and we
        # do not enter passwords.
        for selector in self.SIGNIN_MARKERS:
            try:
                locator = worker.page.locator(selector).first
                if await locator.count() and await locator.is_visible():
                    raise AuthenticationRequired(
                        "Workday requires a signed-in account for this application. "
                        "Run scripts/setup_login.py and sign in manually, then retry."
                    )
            except AuthenticationRequired:
                raise
            except Exception:  # noqa: BLE001
                continue

        if _has_real_form(await worker.discover()):
            return True

        # Workday offers "Autofill with Resume" and "Apply Manually". Manual is
        # the predictable path.
        for selector in ("[data-automation-id='applyManually']",
                         "a:has-text('Apply Manually')",
                         "button:has-text('Apply Manually')"):
            try:
                locator = worker.page.locator(selector).first
                if await locator.count() and await locator.is_visible():
                    await locator.click(timeout=worker.timeout_ms)
                    await worker.settle()
                    await worker.guard()
                    log.info("[workday] Chose 'Apply Manually'")
                    break
            except Exception:  # noqa: BLE001
                continue

        return await super().open_application_form(worker)

    async def advance_step(self, worker) -> bool:
        """Workday's next control is keyed by automation id."""
        for selector in (
            "[data-automation-id='bottom-navigation-next-button']",
            "[data-automation-id='pageFooterNextButton']",
            "button:has-text('Save and Continue')",
            "button:has-text('Continue')",
            "button:has-text('Next')",
        ):
            try:
                locator = worker.page.locator(selector).first
                if await locator.count() and await locator.is_visible() and await locator.is_enabled():
                    await locator.click(timeout=worker.timeout_ms)
                    await worker.settle(idle_ms=2000)
                    await worker.guard()
                    log.info("[workday] Advanced step via %s", selector)
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False
