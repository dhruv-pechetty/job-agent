"""Greenhouse.

Greenhouse boards are the friendliest target: the form is plain HTML with
proper labels, and it is usually already on the job page (or one click away).
Custom questions come through as ``question_*`` fields.
"""

from __future__ import annotations

import re
from typing import List

from browser.site_adapters.base import SiteAdapter


class GreenhouseAdapter(SiteAdapter):
    name = "greenhouse"
    multi_step = False

    apply_button_selectors: List[str] = [
        "#apply_button",
        "a:has-text('Apply for this job')",
        "button:has-text('Apply for this job')",
        "a#apply-button",
        "a:has-text('Apply')",
    ]

    URL_PATTERNS = [
        r"boards\.greenhouse\.io",
        r"job-boards\.greenhouse\.io",
        r"greenhouse\.io/embed",
        r"\.greenhouse\.io/",
    ]

    HTML_MARKERS = [
        "greenhouse.io",
        "grnhse",
        "id=\"grnhse_app\"",
        "data-mapped=\"greenhouse\"",
    ]

    @classmethod
    def matches(cls, url: str, page_html: str = "") -> bool:
        url_l = (url or "").lower()
        if any(re.search(p, url_l) for p in cls.URL_PATTERNS):
            return True
        html_l = (page_html or "").lower()
        return any(marker in html_l for marker in cls.HTML_MARKERS)

    async def before_fill(self, worker) -> None:
        # Greenhouse embeds the form in an iframe on some company sites; the
        # top-level page then has almost no fields. Nothing to do beyond
        # dismissing consent banners, which the base class handles.
        await self.dismiss_overlays(worker)
