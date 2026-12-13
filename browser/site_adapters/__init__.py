"""Per-ATS adapters.

Application forms differ enough between Greenhouse, Lever, Workday and bespoke
career pages that a single code path does not work. Each adapter knows how to
recognise its own pages and how to get from a job URL to a filled-in form.

``get_adapter`` picks one by URL/page content and falls back to
:class:`GenericAdapter`, which relies purely on the accessibility-based field
discovery and works surprisingly often.
"""

from browser.site_adapters.base import SiteAdapter  # noqa: F401
from browser.site_adapters.generic import GenericAdapter
from browser.site_adapters.greenhouse import GreenhouseAdapter
from browser.site_adapters.lever import LeverAdapter
from browser.site_adapters.workday import WorkdayAdapter

#: Order matters - the first adapter that claims the URL wins.
ADAPTERS: list[type[SiteAdapter]] = [
    GreenhouseAdapter,
    LeverAdapter,
    WorkdayAdapter,
]


def get_adapter(url: str, page_html: str = "") -> SiteAdapter:
    """Return the adapter that recognises this application URL."""
    for adapter_cls in ADAPTERS:
        if adapter_cls.matches(url, page_html):
            return adapter_cls()
    return GenericAdapter()


__all__ = [
    "SiteAdapter", "GenericAdapter", "GreenhouseAdapter",
    "LeverAdapter", "WorkdayAdapter", "get_adapter", "ADAPTERS",
]
