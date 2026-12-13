"""Job source interface.

A source turns a :class:`SearchQuery` into :class:`database.models.Job` rows.
Sources fall into two families:

``api``
    Uses a documented public JSON endpoint (Greenhouse, Lever). Cheap, polite,
    no browser needed.
``browser``
    Needs a real session and a Playwright page (LinkedIn, Indeed, Handshake).
    These respect the same stop-on-block rule as everything else: if the site
    presents a CAPTCHA or an auth wall, the source raises and the run moves on
    rather than trying to get around it.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, List, Optional, Sequence

from core.logging_setup import get_logger
from database.models import Job

log = get_logger(__name__)


#: Words carrying no signal in a job title.
_TITLE_STOPWORDS = {"of", "the", "and", "a", "an", "for", "in", "to", "with"}


@dataclass
class SearchQuery:
    """One search across one source."""

    titles: List[str] = field(default_factory=list)
    locations: List[str] = field(default_factory=list)
    keywords: List[str] = field(default_factory=list)
    remote_ok: bool = True
    job_types: List[str] = field(default_factory=list)   # internship, full-time...
    limit_per_title: int = 25
    posted_within_days: Optional[int] = 30

    def matches_title(self, title: str) -> bool:
        """Loose relevance check applied to results a source returns."""
        if not self.titles:
            return True
        import re

        title_l = (title or "").lower()
        for target in self.titles:
            # Keep short-but-meaningful tokens ("ai", "ml", "bi"); a plain
            # length filter would reduce "AI Engineer" to "engineer" and match
            # every engineering posting on the board.
            target_words = [
                w for w in re.split(r"[^a-z0-9+#]+", target.lower())
                if w and w not in _TITLE_STOPWORDS
            ]
            if not target_words:
                continue
            # Word-boundary match so "ai" does not hit inside "maintain".
            hits = sum(1 for w in target_words if re.search(rf"\b{re.escape(w)}\b", title_l))
            # Short targets must match in full; longer ones may drop one word so
            # "Senior Machine Learning Engineer" still matches.
            needed = len(target_words) if len(target_words) <= 2 else len(target_words) - 1
            if hits >= needed:
                return True
        return False


class JobSource:
    """Base class for all connectors."""

    #: Identifier stored on ``jobs.source``.
    name: str = "base"

    #: Whether this source's job URLs lead to a real application form.
    #: Aggregators list postings but put the apply button behind their own
    #: login, so their URLs are useful for finding work and useless for
    #: submitting it. Jobs from these sources are surfaced to the human with a
    #: link instead of being driven by the browser.
    applyable: bool = True

    #: ``api`` or ``browser``.
    kind: str = "api"

    #: Whether a human must sign in first (via ``scripts/setup_login.py``).
    requires_login: bool = False

    #: Seconds to wait between requests, so we stay well inside normal use.
    request_delay: float = 1.5

    def __init__(self, config: Optional[dict] = None) -> None:
        self.config = config or {}

    # ------------------------------------------------------------------ #
    async def search(self, query: SearchQuery, page: Any = None) -> List[Job]:
        """Return jobs matching ``query``.

        ``page`` is a Playwright page, supplied only for browser sources.
        """
        raise NotImplementedError

    async def fetch_description(self, job: Job, page: Any = None) -> Optional[str]:
        """Fetch the full description for a job, if the search did not include it."""
        return job.description

    # ------------------------------------------------------------------ #
    async def polite_delay(self) -> None:
        """Space out requests. Called by subclasses between fetches."""
        await asyncio.sleep(self.request_delay)

    def __repr__(self) -> str:  # pragma: no cover - display only
        return f"<{type(self).__name__} name={self.name!r} kind={self.kind!r}>"


def dedupe_jobs(jobs: Sequence[Job]) -> List[Job]:
    """Collapse duplicates within one batch, preferring direct employer URLs."""
    from database.database import make_dedupe_key

    best: dict[str, Job] = {}
    for job in jobs:
        key = job.dedupe_key or make_dedupe_key(
            job.company, job.title, job.url, job.external_job_id or ""
        )
        job.dedupe_key = key
        incumbent = best.get(key)
        if incumbent is None:
            best[key] = job
            continue
        # Prefer the record that carries a direct apply URL and a description.
        incumbent_score = bool(incumbent.apply_url) * 2 + bool(incumbent.description)
        challenger_score = bool(job.apply_url) * 2 + bool(job.description)
        if challenger_score > incumbent_score:
            best[key] = job
    return list(best.values())
