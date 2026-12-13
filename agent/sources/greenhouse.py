"""Greenhouse job boards.

Greenhouse publishes every board through a documented public JSON endpoint:

    https://boards-api.greenhouse.io/v1/boards/<token>/jobs?content=true

That is far better than scraping - it is stable, it returns the full
description, and it gives us the canonical employer application URL. The board
tokens to poll come from ``config/job_sources.json`` (``board_tokens``) or from
``config/greenhouse_boards.json``.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any, Dict, List, Optional

from core.config import CONFIG_DIR
from core.logging_setup import get_logger
from agent.sources.base import JobSource, SearchQuery
from database.database import make_dedupe_key, utcnow
from database.models import Job

log = get_logger(__name__)

API_TEMPLATE = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"
BOARDS_FILE = CONFIG_DIR / "greenhouse_boards.json"


def strip_html(raw: str) -> str:
    """Turn Greenhouse's HTML description into readable plain text."""
    text = html.unescape(raw or "")
    text = re.sub(r"<\s*br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</\s*(p|div|li|h[1-6])\s*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<\s*li[^>]*>", "- ", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


class GreenhouseSource(JobSource):
    name = "greenhouse"
    kind = "api"
    requires_login = False
    request_delay = 1.0

    def board_tokens(self) -> List[str]:
        """Company board tokens to poll."""
        tokens = list(self.config.get("board_tokens", []))
        if BOARDS_FILE.exists():
            try:
                data = json.loads(BOARDS_FILE.read_text(encoding="utf-8"))
                tokens.extend(data.get("boards", []))
            except json.JSONDecodeError:
                log.warning("%s is not valid JSON", BOARDS_FILE)
        seen, unique = set(), []
        for token in tokens:
            token = str(token).strip()
            if token and token not in seen:
                seen.add(token)
                unique.append(token)
        return unique

    # ------------------------------------------------------------------ #
    async def search(self, query: SearchQuery, page: Any = None) -> List[Job]:
        tokens = self.board_tokens()
        if not tokens:
            log.info(
                "No Greenhouse board tokens configured. Add them to "
                "config/greenhouse_boards.json to search company boards directly."
            )
            return []

        import httpx

        jobs: List[Job] = []
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            for token in tokens:
                url = API_TEMPLATE.format(token=token)
                try:
                    response = await client.get(url)
                    if response.status_code == 404:
                        log.warning("Greenhouse board '%s' not found", token)
                        continue
                    response.raise_for_status()
                    payload: Dict[str, Any] = response.json()
                except Exception as exc:  # noqa: BLE001 - one bad board must not stop the run
                    log.warning("Greenhouse board '%s' failed: %s", token, exc)
                    continue

                for item in payload.get("jobs", []):
                    job = self._to_job(item, token)
                    if job and query.matches_title(job.title):
                        jobs.append(job)

                await self.polite_delay()

        log.info("Greenhouse: %d matching jobs across %d boards", len(jobs), len(tokens))
        return jobs

    # ------------------------------------------------------------------ #
    def _to_job(self, item: Dict[str, Any], token: str) -> Optional[Job]:
        title = (item.get("title") or "").strip()
        url = item.get("absolute_url") or ""
        if not title or not url:
            return None

        company = (
            (item.get("company_name") or "").strip()
            or token.replace("-", " ").title()
        )
        location = (item.get("location") or {}).get("name")
        description = strip_html(item.get("content", ""))

        # Greenhouse metadata often carries employment type / remote flags.
        employment_type = remote_type = None
        for meta in item.get("metadata", []) or []:
            name = str(meta.get("name", "")).lower()
            value = meta.get("value")
            if not value:
                continue
            if "employment" in name or "type" in name:
                employment_type = str(value)
            elif "remote" in name or "workplace" in name:
                remote_type = str(value)

        if remote_type is None and location and "remote" in location.lower():
            remote_type = "Remote"

        external_id = str(item.get("id", ""))
        return Job(
            company=company,
            title=title,
            location=location,
            url=url,
            apply_url=url,          # Greenhouse URLs are the employer's own form
            source=self.name,
            external_job_id=external_id,
            requisition_id=str(item.get("internal_job_id", "")) or None,
            description=description,
            employment_type=employment_type,
            remote_type=remote_type,
            posted_date=(item.get("updated_at") or "")[:10] or None,
            date_found=utcnow(),
            dedupe_key=make_dedupe_key(company, title, url, external_id),
        )
