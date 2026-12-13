"""Job discovery.

Runs every enabled source, deduplicates the results, resolves the direct
employer application URL where possible, and persists new postings.

Discovery never scores and never applies - it only finds. Scoring happens in
:mod:`agent.job_matcher` and is driven by the orchestrator.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

from core.config import Settings, get_settings
from core.errors import AuthenticationRequired, CaptchaDetected
from core.logging_setup import get_logger, log_event
from agent.candidate import CandidateProfile
from agent.sources import build_sources, dedupe_jobs
from agent.sources.base import JobSource, SearchQuery
from database.database import Database
from database.models import Job

log = get_logger(__name__)

#: Related titles searched alongside each target role, so we do not miss a
#: posting purely because of its wording. A role is still only kept if it
#: survives the matcher, so breadth here is cheap.
TITLE_EXPANSIONS: Dict[str, List[str]] = {
    "ai engineer": [
        "AI Engineer", "AI/ML Engineer", "Applied AI Engineer",
        "Generative AI Engineer", "AI Solutions Engineer", "LLM Engineer",
    ],
    "machine learning engineer": [
        "Machine Learning Engineer", "ML Engineer", "Applied Scientist",
        "Machine Learning Intern", "MLOps Engineer",
    ],
    "data scientist": [
        "Data Scientist", "Data Science Intern", "Applied Data Scientist",
        "Data Scientist - Machine Learning", "Quantitative Analyst",
    ],
    "data analyst": [
        "Data Analyst", "Analytics Analyst", "Reporting Analyst",
        "Business Intelligence Analyst",
    ],
    "business analyst": [
        "Business Analyst", "Product Analyst", "Business Systems Analyst",
        "Operations Analyst", "Business Analytics Intern",
    ],
    "software engineer": [
        "Software Engineer", "Software Development Engineer",
        "Backend Engineer", "Full Stack Engineer", "Software Engineering Intern",
    ],
}


def expand_titles(target_roles: Sequence[str], *, include_internships: bool = True) -> List[str]:
    """Turn configured roles into the fuller set of titles to search.

    Searching only one exact string misses most of the market, so each role
    pulls in its known variants, plus internship phrasings when relevant.
    """
    titles: List[str] = []
    for role in target_roles:
        titles.append(role)
        key = role.lower().strip()
        for expansion_key, variants in TITLE_EXPANSIONS.items():
            if expansion_key in key or key in expansion_key:
                titles.extend(variants)
                break

    if include_internships:
        internship_variants = []
        for title in list(titles):
            if "intern" not in title.lower():
                internship_variants.append(f"{title} Intern")
        titles.extend(internship_variants)

    seen, unique = set(), []
    for title in titles:
        key = title.lower().strip()
        if key and key not in seen:
            seen.add(key)
            unique.append(title.strip())
    return unique


@dataclass
class DiscoveryReport:
    """What one discovery run produced."""

    found: int = 0
    new: int = 0
    duplicates: int = 0
    per_source: Dict[str, int] = field(default_factory=dict)
    blocked_sources: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    new_jobs: List[Job] = field(default_factory=list)

    def summary(self) -> str:
        lines = [
            f"Discovered {self.found} postings ({self.new} new, {self.duplicates} already known)"
        ]
        if self.per_source:
            lines.append(
                "By source: " + ", ".join(f"{k}={v}" for k, v in sorted(self.per_source.items()))
            )
        if self.blocked_sources:
            lines.append("Blocked (needs login / bot check): " + ", ".join(self.blocked_sources))
        if self.errors:
            lines.append("Errors: " + "; ".join(self.errors[:3]))
        return "\n".join(lines)


async def _already(jobs: List[Job]) -> List[Job]:
    """Wrap an already-computed result so it can join the gather()."""
    return jobs


class JobFinder:
    """Runs discovery across every configured source."""

    def __init__(
        self,
        db: Database,
        candidate: CandidateProfile,
        settings: Optional[Settings] = None,
        sources: Optional[List[JobSource]] = None,
        page_factory: Optional[Callable[[], Awaitable[Any]]] = None,
        login_grace_seconds: int = 0,
        on_login_needed: Optional[Callable[[str, int], Awaitable[None]]] = None,
    ) -> None:
        self.db = db
        self.candidate = candidate
        self.settings = settings or get_settings()
        self.sources = sources if sources is not None else build_sources()
        #: Opens a fresh browser tab. Supplied by the orchestrator so each
        #: browser-backed source gets its own, letting them run side by side
        #: instead of taking turns with one shared tab.
        self.page_factory = page_factory
        #: How long to hold a tab open on a login page for the human to sign
        #: in. 0 disables the wait entirely (the default for headless runs,
        #: where nobody can see the tab).
        self.login_grace_seconds = login_grace_seconds
        #: Called when a source needs a login, so the user can be told which
        #: site to sign into and how long they have.
        self.on_login_needed = on_login_needed

    # ------------------------------------------------------------------ #
    async def _wait_for_login(self, page: Any, source_name: str) -> bool:
        """Poll until the page stops looking like a login wall.

        Returns True if the user signed in within the grace period. We only
        watch - we never type credentials or touch the form.
        """
        from browser.detectors import PageKind, inspect_page

        deadline = asyncio.get_event_loop().time() + self.login_grace_seconds
        interval = 5.0
        while asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(interval)
            try:
                result = await inspect_page(page)
            except Exception:  # noqa: BLE001 - tab may be navigating
                continue
            if result.kind is not PageKind.LOGIN:
                log.info("%s: signed in, resuming", source_name)
                return True
        log.info("%s: login grace period expired", source_name)
        log_event("LOGIN_GRACE_EXPIRED", source_name, source=source_name)
        return False

    # ------------------------------------------------------------------ #
    def build_query(self, titles: Optional[Sequence[str]] = None) -> SearchQuery:
        """Assemble the search from settings and candidate preferences."""
        prefs = self.candidate.preferences
        roles = list(titles) if titles else (
            self.settings.target_roles or prefs.get("target_roles", [])
        )
        job_types = self.settings.preferred_job_types or prefs.get("job_type_preference", [])
        wants_internship = any("intern" in str(t).lower() for t in job_types)

        return SearchQuery(
            titles=expand_titles(roles, include_internships=wants_internship),
            locations=self.settings.preferred_locations or prefs.get("preferred_locations", []),
            keywords=self.candidate.all_skills[:20],
            remote_ok=str(prefs.get("remote_preference", "")).lower() != "on-site",
            job_types=[str(t) for t in job_types],
        )

    # ------------------------------------------------------------------ #
    async def discover(
        self,
        *,
        titles: Optional[Sequence[str]] = None,
        browser_page: Any = None,
        only_sources: Optional[List[str]] = None,
    ) -> DiscoveryReport:
        """Search every source and persist new postings."""
        query = self.build_query(titles)
        report = DiscoveryReport()

        log.info(
            "Starting discovery across %d sources with %d title variants",
            len(self.sources), len(query.titles),
        )
        log_event("SEARCH_STARTED", f"{len(query.titles)} title variants",
                  sources=[s.name for s in self.sources])

        active = [
            s for s in self.sources
            if not (only_sources and s.name not in only_sources)
        ]

        async def run_source(source: Any, page: Any) -> List[Job]:
            """Search one source, converting its failures into report entries."""
            try:
                jobs = await source.search(query, page=page)
                report.per_source[source.name] = len(jobs)
                log.info("%s: %d jobs", source.name, len(jobs))
                return jobs
            except AuthenticationRequired as exc:
                # Give the human a chance to sign in rather than writing the
                # source off for the whole run. The tab is already open on the
                # login page, so they only have to type credentials - we never
                # do that part.
                if page is not None and self.login_grace_seconds > 0:
                    log.warning(
                        "%s needs a login. Waiting %ds for you to sign in "
                        "in the open tab...", source.name, self.login_grace_seconds
                    )
                    log_event("LOGIN_GRACE_STARTED",
                              f"{source.name}: waiting {self.login_grace_seconds}s "
                              "for you to sign in", source=source.name)
                    if self.on_login_needed is not None:
                        try:
                            await self.on_login_needed(source.name, self.login_grace_seconds)
                        except Exception:  # noqa: BLE001 - notifying must not fail the run
                            log.debug("Could not send the login prompt", exc_info=True)

                    if await self._wait_for_login(page, source.name):
                        try:
                            jobs = await source.search(query, page=page)
                            report.per_source[source.name] = len(jobs)
                            log.info("%s: %d jobs after you signed in",
                                     source.name, len(jobs))
                            log_event("LOGIN_GRACE_SUCCEEDED", source.name,
                                      source=source.name)
                            return jobs
                        except Exception as retry_exc:  # noqa: BLE001
                            log.warning("%s still failed after login: %s",
                                        source.name, retry_exc)

                log.warning("%s is blocked: %s", source.name, exc)
                report.blocked_sources.append(source.name)
                log_event("SOURCE_BLOCKED", str(exc)[:200], source=source.name)
            except CaptchaDetected as exc:
                # Never wait this one out or attempt it - a CAPTCHA is a
                # deliberate signal that automation is unwelcome here.
                log.warning("%s is blocked by a CAPTCHA: %s", source.name, exc)
                report.blocked_sources.append(source.name)
                log_event("SOURCE_BLOCKED", str(exc)[:200], source=source.name)
            except Exception as exc:  # noqa: BLE001 - one source must not end the run
                log.error("%s failed: %s", source.name, exc, exc_info=True)
                report.errors.append(f"{source.name}: {exc}")
                log_event("SOURCE_ERROR", str(exc)[:200], source=source.name)
            return []

        # Sources run side by side rather than one after another. Previously
        # every browser source took over the same single tab in turn, so the
        # window jumped between sites and the whole pass took as long as the
        # sum of its parts.
        api_sources = [s for s in active if s.kind != "browser"]
        browser_sources = [s for s in active if s.kind == "browser"]

        tasks = [run_source(s, None) for s in api_sources]

        pages: List[Any] = []
        if browser_sources:
            if self.page_factory is not None:
                # Each browser source gets its own tab, so they never fight
                # over navigation and the user can watch them work in parallel.
                for source in browser_sources:
                    try:
                        page = await self.page_factory()
                    except Exception as exc:  # noqa: BLE001
                        log.warning("Could not open a tab for %s: %s", source.name, exc)
                        page = browser_page
                    pages.append(page)
                    tasks.append(run_source(source, page))
            elif browser_page is not None:
                # One shared tab: fall back to sequential for these, since
                # concurrent navigation on a single page would interleave.
                log.info("No page factory - running %d browser source(s) sequentially",
                         len(browser_sources))
                for source in browser_sources:
                    collected_seq = await run_source(source, browser_page)
                    tasks.append(_already(collected_seq))
            else:
                for source in browser_sources:
                    log.info("Skipping %s - needs a browser page and none was supplied",
                             source.name)

        collected: List[Job] = []
        if tasks:
            for result in await asyncio.gather(*tasks, return_exceptions=True):
                if isinstance(result, BaseException):
                    log.error("Source task failed: %s", result)
                    continue
                collected.extend(result)

        for page in pages:
            if page is not None and page is not browser_page:
                try:
                    await page.close()
                except Exception:  # noqa: BLE001 - closing a tab must not fail a run
                    pass

        # Collapse duplicates found across sources before touching the database.
        unique = dedupe_jobs(collected)
        report.found = len(unique)
        log.info("Collected %d postings, %d unique", len(collected), len(unique))

        for job in unique:
            if self._is_excluded(job):
                continue
            stored, created = self.db.upsert_job(job)
            if created:
                report.new += 1
                report.new_jobs.append(stored)
                self.db.record_event(
                    "JOB_FOUND", stored.summary(), job_id=stored.id,
                    metadata={"source": stored.source, "url": stored.url},
                )
                log_event("JOB_FOUND", stored.summary(), job_id=stored.id,
                          company=stored.company, source=stored.source)
            else:
                report.duplicates += 1

        log.info(report.summary())
        log_event("SEARCH_COMPLETED", report.summary().replace("\n", " | "),
                  found=report.found, new=report.new)
        return report

    # ------------------------------------------------------------------ #
    def _is_excluded(self, job: Job) -> bool:
        """Drop postings the user has explicitly excluded."""
        company = (job.company or "").lower()
        for excluded in self.settings.excluded_companies:
            if excluded.lower() in company:
                log.debug("Excluding %s (excluded company)", job.summary())
                return True
        title = (job.title or "").lower()
        for excluded in self.settings.excluded_roles:
            if excluded.lower() in title:
                log.debug("Excluding %s (excluded role)", job.summary())
                return True
        return False

    # ------------------------------------------------------------------ #
    async def enrich_descriptions(self, jobs: Sequence[Job], browser_page: Any = None) -> int:
        """Fill in descriptions for jobs whose source returned only a summary."""
        by_source = {s.name: s for s in self.sources}
        enriched = 0
        for job in jobs:
            if job.description and len(job.description) > 300:
                continue
            source = by_source.get(job.source)
            if source is None:
                continue
            try:
                description = await source.fetch_description(job, page=browser_page)
            except (CaptchaDetected, AuthenticationRequired) as exc:
                log.warning("Stopping enrichment for %s: %s", job.source, exc)
                break
            except Exception as exc:  # noqa: BLE001
                log.debug("Could not enrich %s: %s", job.summary(), exc)
                continue
            if description and job.id:
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE jobs SET description = ? WHERE id = ?", (description, job.id)
                    )
                enriched += 1
                await asyncio.sleep(1.0)
        if enriched:
            log.info("Enriched %d job descriptions", enriched)
        return enriched


def resolve_direct_apply_url(job: Job) -> Optional[str]:
    """Best guess at the employer's own application URL for a board posting.

    We prefer applying on the company's own ATS over a third-party board, both
    because it is more reliable and because it is what the employer actually
    tracks. Returns ``None`` when we cannot determine one safely.
    """
    url = job.url or ""
    if re.search(r"(greenhouse\.io|lever\.co|myworkdayjobs\.com|ashbyhq\.com|smartrecruiters\.com)", url):
        return url  # already the employer's ATS
    return job.apply_url or None
