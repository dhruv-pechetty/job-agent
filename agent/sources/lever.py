"""Lever job boards.

Lever exposes a documented public postings endpoint:

    https://api.lever.co/v0/postings/<company>?mode=json

Like Greenhouse, this returns the canonical employer application URL and the
full description, so no scraping is required.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from core.config import CONFIG_DIR
from core.logging_setup import get_logger
from agent.sources.base import JobSource, SearchQuery
from agent.sources.greenhouse import strip_html
from database.database import make_dedupe_key, utcnow
from database.models import Job

log = get_logger(__name__)

API_TEMPLATE = "https://api.lever.co/v0/postings/{company}?mode=json"
COMPANIES_FILE = CONFIG_DIR / "lever_companies.json"


class LeverSource(JobSource):
    name = "lever"
    kind = "api"
    requires_login = False
    request_delay = 1.0

    def companies(self) -> List[str]:
        names = list(self.config.get("companies", []))
        if COMPANIES_FILE.exists():
            try:
                data = json.loads(COMPANIES_FILE.read_text(encoding="utf-8"))
                names.extend(data.get("companies", []))
            except json.JSONDecodeError:
                log.warning("%s is not valid JSON", COMPANIES_FILE)
        seen, unique = set(), []
        for name in names:
            name = str(name).strip()
            if name and name not in seen:
                seen.add(name)
                unique.append(name)
        return unique

    # ------------------------------------------------------------------ #
    async def search(self, query: SearchQuery, page: Any = None) -> List[Job]:
        companies = self.companies()
        if not companies:
            log.info(
                "No Lever companies configured. Add them to "
                "config/lever_companies.json to search their boards directly."
            )
            return []

        import httpx

        jobs: List[Job] = []
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            for company in companies:
                try:
                    response = await client.get(API_TEMPLATE.format(company=company))
                    if response.status_code == 404:
                        log.warning("Lever company '%s' not found", company)
                        continue
                    response.raise_for_status()
                    payload = response.json()
                except Exception as exc:  # noqa: BLE001
                    log.warning("Lever company '%s' failed: %s", company, exc)
                    continue

                for item in payload:
                    job = self._to_job(item, company)
                    if job and query.matches_title(job.title):
                        jobs.append(job)

                await self.polite_delay()

        log.info("Lever: %d matching jobs across %d companies", len(jobs), len(companies))
        return jobs

    # ------------------------------------------------------------------ #
    def _to_job(self, item: Dict[str, Any], company_slug: str) -> Optional[Job]:
        title = (item.get("text") or "").strip()
        url = item.get("hostedUrl") or item.get("applyUrl") or ""
        if not title or not url:
            return None

        categories = item.get("categories") or {}
        location = categories.get("location")
        commitment = categories.get("commitment")
        workplace = categories.get("workplaceType")

        description = strip_html(item.get("descriptionPlain") or item.get("description") or "")
        for section in item.get("lists", []) or []:
            heading = strip_html(section.get("text", ""))
            body = strip_html(section.get("content", ""))
            if heading or body:
                description += f"\n\n{heading}\n{body}"

        external_id = str(item.get("id", ""))
        company = company_slug.replace("-", " ").title()
        apply_url = item.get("applyUrl") or (url.rstrip("/") + "/apply")

        return Job(
            company=company,
            title=title,
            location=location,
            url=url,
            apply_url=apply_url,
            source=self.name,
            external_job_id=external_id,
            description=description.strip(),
            employment_type=commitment,
            remote_type=workplace,
            posted_date=None,
            date_found=utcnow(),
            dedupe_key=make_dedupe_key(company, title, url, external_id),
        )
