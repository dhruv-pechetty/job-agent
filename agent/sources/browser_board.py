"""Shared behaviour for job boards that need a real browser session.

LinkedIn, Indeed and Handshake all require a signed-in session and render their
results client-side, so they need a Playwright page rather than an API call.

Three rules apply to every subclass:

* We never log in programmatically. The human signs in once through
  ``scripts/setup_login.py`` and the persistent browser profile keeps that
  session.
* A CAPTCHA, bot-check or auth wall ends the search for that source. We do not
  retry harder, rotate anything, or try to look less like a browser automation
  tool - we report it and move on.
* Requests are spaced out and result counts are capped.
"""

from __future__ import annotations

import asyncio
from typing import Any, List
from urllib.parse import quote_plus

from core.errors import AuthenticationRequired, CaptchaDetected
from core.logging_setup import get_logger
from agent.sources.base import JobSource, SearchQuery
from database.models import Job

log = get_logger(__name__)


class BrowserJobSource(JobSource):
    """Base for login-gated, browser-rendered boards."""

    kind = "browser"
    requires_login = True
    request_delay = 3.0

    #: Cap on result pages per search term, to stay within normal browsing.
    max_pages: int = 2

    #: Bounds on how much work one source may do in a single discovery pass.
    #: Without these a source can run for an hour and the pass never ends.
    max_titles: int = 12
    max_locations: int = 2
    max_searches: int = 20
    time_budget_seconds: int = 300

    # ------------------------------------------------------------------ #
    async def search(self, query: SearchQuery, page: Any = None) -> List[Job]:
        if page is None:
            log.warning("%s needs a browser page; skipping this source", self.name)
            return []

        from browser.playwright_worker import PlaywrightWorker

        worker = PlaywrightWorker(page)
        jobs: List[Job] = []

        # 57 titles x 5 locations is 285 searches, each of which is at least one
        # page load plus a polite delay - roughly an hour per source, so a run
        # never finished and browser windows sat open the whole time. Both a
        # count cap and a wall-clock budget apply; whichever bites first wins.
        combos = self.plan(query)
        deadline = asyncio.get_event_loop().time() + self.time_budget_seconds
        log.info(
            "%s: %d search(es) planned, %ds budget",
            self.name, len(combos), self.time_budget_seconds,
        )

        for index, (title, location) in enumerate(combos, start=1):
            if asyncio.get_event_loop().time() > deadline:
                log.info(
                    "%s: time budget reached after %d/%d searches - stopping with "
                    "%d jobs", self.name, index - 1, len(combos), len(jobs)
                )
                break
            try:
                found = await self._search_one(worker, query, title, location)
                jobs.extend(found)
            except (CaptchaDetected, AuthenticationRequired) as exc:
                # This is the designed stopping point, not an error to retry.
                log.warning("%s: stopping this source - %s", self.name, exc)
                return jobs
            except Exception as exc:  # noqa: BLE001 - one query must not kill the run
                log.error("%s search failed for %r in %r: %s", self.name, title, location, exc)
            await self.polite_delay()

        log.info("%s: %d jobs collected", self.name, len(jobs))
        return jobs

    # ------------------------------------------------------------------ #
    def plan(self, query: SearchQuery) -> List[tuple]:
        """Choose which (title, location) pairs are worth loading a page for.

        Breadth is spent on titles rather than locations: the same posting
        usually appears under several nearby cities, whereas a title the
        candidate never searched cannot appear at all. Locations are therefore
        trimmed harder than titles.
        """
        titles = list(query.titles or [""])[: self.max_titles]
        locations = list(query.locations or [""])[: self.max_locations]

        pairs: List[tuple] = []
        for title in titles:
            for location in locations:
                pairs.append((title, location))
                if len(pairs) >= self.max_searches:
                    return pairs
        return pairs

    # ------------------------------------------------------------------ #
    async def _search_one(
        self, worker: Any, query: SearchQuery, title: str, location: str
    ) -> List[Job]:
        """Run one (title, location) search. Implemented by subclasses."""
        raise NotImplementedError

    # ------------------------------------------------------------------ #
    @staticmethod
    def encode(value: str) -> str:
        return quote_plus(value or "")

    async def scroll_results(self, page: Any, times: int = 3, pause: float = 1.2) -> None:
        """Trigger lazy-loading of a results list."""
        for _ in range(times):
            try:
                await page.mouse.wheel(0, 2400)
            except Exception:  # noqa: BLE001
                break
            await asyncio.sleep(pause)

    async def text_of(self, locator: Any, default: str = "") -> str:
        try:
            if await locator.count() == 0:
                return default
            return ((await locator.first.inner_text()) or default).strip()
        except Exception:  # noqa: BLE001
            return default

    async def attr_of(self, locator: Any, name: str, default: str = "") -> str:
        try:
            if await locator.count() == 0:
                return default
            return ((await locator.first.get_attribute(name)) or default).strip()
        except Exception:  # noqa: BLE001
            return default
