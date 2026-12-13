"""Indeed.

Indeed does not require a login to browse, but it does deploy bot detection.
This connector stops at the first challenge - see the class docstring in
:mod:`agent.sources.browser_board`.
"""

from __future__ import annotations

from typing import Any, List

from core.logging_setup import get_logger
from agent.sources.browser_board import BrowserJobSource
from agent.sources.base import SearchQuery
from database.database import make_dedupe_key, utcnow
from database.models import Job

log = get_logger(__name__)

SEARCH_URL = "https://www.indeed.com/jobs?q={kw}&l={loc}&fromage=30"


class IndeedSource(BrowserJobSource):
    name = "indeed"
    requires_login = False
    max_pages = 1
    request_delay = 4.0

    async def _search_one(
        self, worker: Any, query: SearchQuery, title: str, location: str
    ) -> List[Job]:
        url = SEARCH_URL.format(kw=self.encode(title), loc=self.encode(location or "United States"))
        await worker.navigate(url)
        await self.scroll_results(worker.page, times=2)

        page = worker.page
        cards = page.locator("div.job_seen_beacon, td.resultContent, div[data-jk]")
        count = min(await cards.count(), query.limit_per_title)
        log.info("Indeed: %d cards for %r", count, title)

        jobs: List[Job] = []
        for i in range(count):
            card = cards.nth(i)
            try:
                job_title = await self.text_of(card.locator("h2.jobTitle span, h2 a span, .jobTitle"))
                company = await self.text_of(card.locator("[data-testid='company-name'], .companyName"))
                loc_text = await self.text_of(card.locator("[data-testid='text-location'], .companyLocation"))
                href = await self.attr_of(card.locator("a[href*='/rc/clk'], a[href*='/viewjob'], h2 a"), "href")
                job_key = await self.attr_of(card, "data-jk")
            except Exception as exc:  # noqa: BLE001
                log.debug("Indeed card %d unreadable: %s", i, exc)
                continue

            if not job_title or not (href or job_key):
                continue
            if not query.matches_title(job_title):
                continue

            if job_key:
                href = f"https://www.indeed.com/viewjob?jk={job_key}"
            elif href.startswith("/"):
                href = "https://www.indeed.com" + href

            jobs.append(
                Job(
                    company=company or "UNKNOWN",
                    title=job_title,
                    location=loc_text or location,
                    url=href,
                    source=self.name,
                    external_job_id=job_key or None,
                    date_found=utcnow(),
                    dedupe_key=make_dedupe_key(company, job_title, href, job_key),
                )
            )
        return jobs
