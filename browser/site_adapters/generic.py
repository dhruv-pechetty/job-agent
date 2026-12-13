"""Fallback adapter for company career pages and unknown ATSs.

Relies entirely on accessibility-based field discovery, which handles most
plain HTML application forms without any site-specific knowledge.
"""

from __future__ import annotations

from browser.site_adapters.base import SiteAdapter


class GenericAdapter(SiteAdapter):
    name = "generic"
    multi_step = False

    @classmethod
    def matches(cls, url: str, page_html: str = "") -> bool:
        # The registry falls back to this adapter explicitly; it never claims a
        # URL on its own.
        return False

    async def before_fill(self, worker) -> None:
        await self.dismiss_overlays(worker)
