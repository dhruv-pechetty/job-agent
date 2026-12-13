"""Lever.

Lever posts live at ``jobs.lever.co/<company>/<id>`` and the application form
is at the same URL plus ``/apply``. Navigating there directly is more reliable
than hunting for the Apply button.
"""

from __future__ import annotations

import re
from typing import List

from core.logging_setup import get_logger
from browser.site_adapters.base import SiteAdapter, _has_real_form

log = get_logger(__name__)


class LeverAdapter(SiteAdapter):
    name = "lever"
    multi_step = False

    apply_button_selectors: List[str] = [
        "a.postings-btn:has-text('Apply')",
        "a:has-text('Apply for this job')",
        "a:has-text('Apply')",
    ]

    URL_PATTERNS = [r"jobs\.lever\.co", r"jobs\.eu\.lever\.co", r"hire\.lever\.co"]
    HTML_MARKERS = ["lever.co", "postings-btn", "lever-application"]

    @classmethod
    def matches(cls, url: str, page_html: str = "") -> bool:
        url_l = (url or "").lower()
        if any(re.search(p, url_l) for p in cls.URL_PATTERNS):
            return True
        return any(m in (page_html or "").lower() for m in cls.HTML_MARKERS)

    async def open_application_form(self, worker) -> bool:
        """Prefer the canonical ``/apply`` URL over clicking around."""
        await self.dismiss_overlays(worker)
        if _has_real_form(await worker.discover()):
            return True

        url = worker.page.url
        if "jobs.lever.co" in url and not url.rstrip("/").endswith("/apply"):
            apply_url = url.split("?")[0].rstrip("/") + "/apply"
            log.info("[lever] Navigating directly to %s", apply_url)
            try:
                await worker.navigate(apply_url)
                if _has_real_form(await worker.discover()):
                    return True
            except Exception as exc:  # noqa: BLE001 - fall back to clicking
                log.debug("[lever] Direct /apply navigation failed: %s", exc)

        return await super().open_application_form(worker)
