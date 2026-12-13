"""LinkedIn Jobs.

Requires a signed-in session established once via ``scripts/setup_login.py``.
LinkedIn is aggressive about automation; if it presents a challenge this
connector stops immediately and reports it rather than pushing through.
"""

from __future__ import annotations

from typing import Any, List

from core.logging_setup import get_logger
from agent.sources.browser_board import BrowserJobSource
from agent.sources.base import SearchQuery
from database.database import make_dedupe_key, utcnow
from database.models import Job

log = get_logger(__name__)

SEARCH_URL = "https://www.linkedin.com/jobs/search/?keywords={kw}&location={loc}&f_TPR=r2592000"


class LinkedInSource(BrowserJobSource):
    name = "linkedin"
    max_pages = 1

    async def _search_one(
        self, worker: Any, query: SearchQuery, title: str, location: str
    ) -> List[Job]:
        url = SEARCH_URL.format(kw=self.encode(title), loc=self.encode(location or "United States"))
        # navigate() raises CaptchaDetected / AuthenticationRequired, which the
        # base class turns into "stop this source".
        await worker.navigate(url)
        await self.scroll_results(worker.page, times=3)

        page = worker.page
        cards = page.locator("div.job-card-container, li.jobs-search-results__list-item, div[data-job-id]")
        count = min(await cards.count(), query.limit_per_title)
        log.info("LinkedIn: %d cards for %r", count, title)

        jobs: List[Job] = []
        for i in range(count):
            card = cards.nth(i)
            try:
                job_title = await self.text_of(card.locator("a.job-card-list__title, .job-card-list__title--link, h3"))
                company = await self.text_of(card.locator(".job-card-container__primary-description, .artdeco-entity-lockup__subtitle, h4"))
                loc_text = await self.text_of(card.locator(".job-card-container__metadata-item, .job-search-card__location"))
                href = await self.attr_of(card.locator("a[href*='/jobs/view/']"), "href")
                job_id = await self.attr_of(card, "data-job-id")
            except Exception as exc:  # noqa: BLE001 - skip an unreadable card
                log.debug("LinkedIn card %d unreadable: %s", i, exc)
                continue

            if not job_title or not href:
                continue
            if not query.matches_title(job_title):
                continue

            if href.startswith("/"):
                href = "https://www.linkedin.com" + href
            href = href.split("?")[0]

            jobs.append(
                Job(
                    company=company or "UNKNOWN",
                    title=job_title,
                    location=loc_text or location,
                    url=href,
                    apply_url=None,   # resolved later; we prefer the employer's own form
                    source=self.name,
                    external_job_id=job_id or href.rstrip("/").split("/")[-1],
                    date_found=utcnow(),
                    dedupe_key=make_dedupe_key(company, job_title, href, job_id),
                )
            )
        return jobs

    async def fetch_description(self, job: Job, page: Any = None) -> str | None:
        """Open the posting and read its description."""
        if page is None:
            return job.description
        from browser.playwright_worker import PlaywrightWorker

        worker = PlaywrightWorker(page)
        try:
            await worker.navigate(job.url)
            body = await self.text_of(
                page.locator(".jobs-description__content, .show-more-less-html__markup, #job-details")
            )
            return body or await worker.page_text()
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not fetch LinkedIn description for %s: %s", job.summary(), exc)
            return job.description
