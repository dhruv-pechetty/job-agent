"""Handshake.

University-facing board, so it is often the best source of genuinely
entry-level and internship postings. It requires a school SSO login, which the
human performs once through ``scripts/setup_login.py``.
"""

from __future__ import annotations

from typing import Any, List

from core.logging_setup import get_logger
from agent.sources.browser_board import BrowserJobSource
from agent.sources.base import SearchQuery
from database.database import make_dedupe_key, utcnow
from database.models import Job

log = get_logger(__name__)

SEARCH_URL = "https://app.joinhandshake.com/stu/postings?query={kw}&per_page=25"


class HandshakeSource(BrowserJobSource):
    name = "handshake"
    requires_login = True
    max_pages = 1

    async def _search_one(
        self, worker: Any, query: SearchQuery, title: str, location: str
    ) -> List[Job]:
        await worker.navigate(SEARCH_URL.format(kw=self.encode(title)))
        await self.scroll_results(worker.page, times=3)

        page = worker.page
        cards = page.locator("[data-hook='jobs-card'], div[class*='JobCard'], a[href*='/stu/jobs/']")
        count = min(await cards.count(), query.limit_per_title)
        log.info("Handshake: %d cards for %r", count, title)

        jobs: List[Job] = []
        for i in range(count):
            card = cards.nth(i)
            try:
                job_title = await self.text_of(card.locator("[data-hook='job-title'], h3, h2"))
                company = await self.text_of(card.locator("[data-hook='employer-name'], [class*='employer']"))
                loc_text = await self.text_of(card.locator("[data-hook='job-location'], [class*='location']"))
                href = await self.attr_of(card.locator("a[href*='/stu/jobs/']"), "href")
                if not href:
                    href = await self.attr_of(card, "href")
            except Exception as exc:  # noqa: BLE001
                log.debug("Handshake card %d unreadable: %s", i, exc)
                continue

            if not job_title or not href:
                continue
            if not query.matches_title(job_title):
                continue

            if href.startswith("/"):
                href = "https://app.joinhandshake.com" + href
            job_id = href.rstrip("/").split("/")[-1]

            jobs.append(
                Job(
                    company=company or "UNKNOWN",
                    title=job_title,
                    location=loc_text or location,
                    url=href,
                    source=self.name,
                    external_job_id=job_id,
                    employment_type="internship" if "intern" in job_title.lower() else None,
                    date_found=utcnow(),
                    dedupe_key=make_dedupe_key(company, job_title, href, job_id),
                )
            )
        return jobs
