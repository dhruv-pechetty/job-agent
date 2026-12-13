"""JobRight.

An aggregator whose public list pages carry three things the other sources do
not state directly: an experience level, a years-of-experience figure, and a
per-posting H-1B sponsorship signal. For a candidate who needs future
sponsorship that last one is worth more than the extra volume.

Scope is deliberately limited to what ``jobright.ai/robots.txt`` allows:
``/jobs/<slug>`` list pages and the ``/jobs/info/<id>`` postings they link to.
The personalised areas - ``/matching``, ``/jobs/recommend``, ``/jobs/liked``,
``/jobs/profile`` - are Disallow'd there, so this source never touches them and
never signs in. No login means no session to expire and no account to put at
risk.
"""

from __future__ import annotations

import html
import re
from typing import Any, List, Optional

from core.logging_setup import get_logger
from agent.sources.browser_board import BrowserJobSource
from agent.sources.base import SearchQuery
from database.database import make_dedupe_key, utcnow
from database.models import Job

log = get_logger(__name__)

BASE = "https://jobright.ai"

#: Public list pages. The H-1B variant is first because a posting that appears
#: there carries a sponsorship signal, which is the point of using this source.
LIST_PATHS = [
    "/jobs/h1b-visa-sponsored-{role}-jobs-in-{loc}",
    "/jobs/{role}-jobs-in-{loc}",
]

#: Card metadata lines, matched against the card's text rather than its CSS
#: classes - the classes are build-hashed (``index_job-card__oqX1M``) and change
#: on every deploy, while these labels are user-visible copy.
_EMPLOYMENT = re.compile(r"^(full-?time|part-?time|contract|intern(ship)?|temporary)$", re.I)
_REMOTE = re.compile(r"^(remote|onsite|on-?site|hybrid)$", re.I)
_LOCATION = re.compile(r"^[A-Z][A-Za-z .'-]+,\s*[A-Z]{2}$|^United States$|^Remote$")
_SALARY = re.compile(r"\$\s?\d", re.I)
_YEARS = re.compile(r"(\d{1,2})\+?\s*years?\s*exp", re.I)
# JobRight's level values always carry the word "Level" ("Entry Level",
# "Mid Level"). A bare "Internship" is the employment type, not a level, and
# listing it here shadowed the employment match.
_LEVEL = re.compile(r"^(entry|junior|mid|senior|director|executive)\s+level$", re.I)
_AGE = re.compile(r"(minute|hour|day|week|month)s?\s+ago$", re.I)
_H1B = re.compile(r"h-?1b\s+sponsor", re.I)

#: Noise that appears in every card and never describes the job.
_SKIP_LINE = re.compile(
    r"^(early applicant|apply now|match score|/|less than \d+ applicants|"
    r"\d+\+? applicants|raised \$|be an early applicant|actively hiring|"
    r"\d+ school alum|\d+% match|\d+%$|"
    r"(strong|good|fair|weak) match$|the overall match|"
    # NB: do not add "h1b sponsor" here - _H1B captures that line, and it is
    # the single most valuable field on the card for this candidate.
    r"growth opportunit|insider connection)",
    re.I,
)


def slugify(text: str) -> str:
    """'AI/ML Engineer' -> 'ai-ml-engineer', matching JobRight's URL style."""
    s = (text or "").lower().strip()
    s = re.sub(r"[/&+]", " ", s)
    s = re.sub(r"[^a-z0-9\s-]", "", s)
    s = re.sub(r"[\s-]+", "-", s)
    return s.strip("-")


def location_slug(location: str) -> str:
    """'Dallas, TX' -> 'dallas-tx'; empty or Remote -> 'united-states'."""
    loc = (location or "").strip()
    if not loc or loc.lower() == "remote":
        return "united-states"
    return slugify(loc)


class JobRightSource(BrowserJobSource):
    name = "jobright"
    #: Public pages only - see the module docstring.
    requires_login = False
    #: The APPLY NOW button on a jobright.ai posting is a script behind their
    #: login, not a link to the employer's form. Great for discovery - the
    #: H-1B signal and stated experience level are not available elsewhere -
    #: but the browser cannot apply through it.
    applyable = False
    max_pages = 1

    # ------------------------------------------------------------------ #
    @staticmethod
    def parse_card(text: str) -> dict:
        """Pull fields out of one card's visible text.

        The card renders as a predictable run of lines:

            18 minutes ago / Early applicant / Junior Data Analyst /
            Morgan Stanley / <company blurb> / Dallas, TX / Full-time /
            $80K/yr - $100K/yr / Onsite / Entry Level / 0+ years exp /
            H1B Sponsor Likely

        Rather than trust the order, each line is classified by what it looks
        like; the first two unclassified lines are the title and company.
        """
        out: dict = {
            "title": None, "company": None, "location": None,
            "employment_type": None, "remote_type": None, "salary": None,
            "years": None, "level": None, "h1b_signal": None,
        }
        unclassified: List[str] = []

        for raw in html.unescape(text or "").splitlines():
            line = raw.strip()
            if not line or _SKIP_LINE.match(line) or _AGE.search(line):
                continue
            if _H1B.search(line):
                out["h1b_signal"] = line
                continue
            if _LEVEL.match(line):
                out["level"] = line
                continue
            m = _YEARS.search(line)
            if m:
                out["years"] = int(m.group(1))
                continue
            if _SALARY.search(line):
                out["salary"] = line
                continue
            if _REMOTE.match(line):
                out["remote_type"] = line
                continue
            if _EMPLOYMENT.match(line):
                out["employment_type"] = line
                continue
            if _LOCATION.match(line) and out["location"] is None:
                out["location"] = line
                continue
            unclassified.append(line)

        if unclassified:
            out["title"] = unclassified[0]
        if len(unclassified) > 1:
            out["company"] = unclassified[1]
        return out

    # ------------------------------------------------------------------ #
    async def _search_one(
        self, worker: Any, query: SearchQuery, title: str, location: str
    ) -> List[Job]:
        jobs: List[Job] = []
        role, loc = slugify(title), location_slug(location)
        if not role:
            return jobs

        for path in LIST_PATHS:
            url = BASE + path.format(role=role, loc=loc)
            try:
                await worker.navigate(url)
            except Exception as exc:  # noqa: BLE001 - a 404 slug is normal
                log.debug("JobRight: %s unreachable (%s)", url, exc)
                continue

            await self.scroll_results(worker.page, times=2)

            # Each posting renders as two anchors to the same /jobs/info/ URL:
            # the job card, and a small match-score chip beside it. Taking every
            # anchor counted each job twice and handed the chip's text
            # ("96% | STRONG MATCH") to the parser as if it were a posting.
            # Group by href and keep the richest text - structural, so it
            # survives the layout changing again.
            try:
                raw = await worker.page.evaluate(
                    """() => {
                        const best = {};
                        for (const a of document.querySelectorAll('a[href*="/jobs/info/"]')) {
                            const href = a.getAttribute('href');
                            const text = a.innerText || '';
                            if (!href) continue;
                            if (!best[href] || text.length > best[href].length) {
                                best[href] = text;
                            }
                        }
                        return Object.entries(best).map(([href, text]) => ({href, text}));
                    }"""
                )
            except Exception as exc:  # noqa: BLE001
                log.debug("JobRight: could not read cards (%s)", exc)
                continue

            cards_data = [c for c in raw if c.get("href")][: query.limit_per_title]
            if not cards_data:
                continue
            log.info("JobRight: %d postings for %r in %r",
                     len(cards_data), title, location)

            for entry in cards_data:
                href = entry["href"]
                text = entry.get("text") or ""

                parsed = self.parse_card(text)
                job_title = parsed["title"]
                if not job_title or not query.matches_title(job_title):
                    continue

                if href.startswith("/"):
                    href = BASE + href
                external_id = href.rstrip("/").split("/")[-1].split("?")[0]

                # The sponsorship signal and stated experience are the reason
                # this source earns its place - keep them in the description so
                # the matcher and the approval card can both see them.
                notes = [n for n in (
                    parsed["level"],
                    f"{parsed['years']}+ years exp" if parsed["years"] is not None else None,
                    parsed["h1b_signal"],
                    parsed["salary"],
                ) if n]

                jobs.append(Job(
                    company=parsed["company"] or "UNKNOWN",
                    title=job_title,
                    location=parsed["location"] or location,
                    url=href,
                    source=self.name,
                    external_job_id=external_id,
                    description=" | ".join(notes),
                    employment_type=parsed["employment_type"],
                    remote_type=parsed["remote_type"],
                    salary_text=parsed["salary"],
                    date_found=utcnow(),
                    dedupe_key=make_dedupe_key(
                        parsed["company"] or "", job_title, parsed["location"] or location
                    ),
                ))

            if jobs:
                break  # the H-1B list already answered; skip the generic one

        return jobs
