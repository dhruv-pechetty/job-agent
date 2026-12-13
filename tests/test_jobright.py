"""JobRight source.

The card layout is parsed from visible text rather than CSS classes - the
classes are build-hashed (``index_job-card__oqX1M``) and change on every
deploy, while the user-visible labels are stable.
"""

from __future__ import annotations

import pytest

from agent.sources.jobright import JobRightSource, location_slug, slugify

REAL_CARD = """18 minutes ago
Early applicant
Junior Data Analyst
Morgan Stanley
/
Global investment banking, securities, wealth and investment management services
Dallas, TX
Full-time
$80K/yr - $100K/yr
Onsite
Entry Level
0+ years exp
Less than 25 applicants
APPLY NOW
MATCH SCORE
H1B Sponsor Likely"""


class TestCardParsing:
    def test_extracts_every_field_from_a_real_card(self):
        p = JobRightSource.parse_card(REAL_CARD)
        assert p["title"] == "Junior Data Analyst"
        assert p["company"] == "Morgan Stanley"
        assert p["location"] == "Dallas, TX"
        assert p["employment_type"] == "Full-time"
        assert p["remote_type"] == "Onsite"
        assert p["salary"] == "$80K/yr - $100K/yr"
        assert p["years"] == 0
        assert p["level"] == "Entry Level"
        assert "H1B" in p["h1b_signal"]

    def test_html_entities_are_decoded(self):
        card = "1 hour ago\nData Analyst - Marketing &amp; Growth\nTeamHealth\nDallas, TX"
        assert "&" in JobRightSource.parse_card(card)["title"]
        assert "&amp;" not in JobRightSource.parse_card(card)["title"]

    def test_missing_fields_do_not_raise(self):
        p = JobRightSource.parse_card("2 days ago\nData Analyst\nSome Company")
        assert p["title"] == "Data Analyst"
        assert p["company"] == "Some Company"
        assert p["salary"] is None and p["years"] is None

    def test_empty_card(self):
        p = JobRightSource.parse_card("")
        assert p["title"] is None

    @pytest.mark.parametrize("line,field,value", [
        ("Remote", "remote_type", "Remote"),
        ("Hybrid", "remote_type", "Hybrid"),
        ("Part-time", "employment_type", "Part-time"),
        ("Internship", "employment_type", "Internship"),
        ("Senior Level", "level", "Senior Level"),
        ("3+ years exp", "years", 3),
    ])
    def test_individual_metadata_lines(self, line, field, value):
        p = JobRightSource.parse_card(f"1 hour ago\nData Analyst\nAcme\n{line}")
        assert p[field] == value

    def test_noise_lines_are_not_mistaken_for_the_title(self):
        card = "5 minutes ago\nEarly applicant\nData Scientist\nStripe\nAPPLY NOW\nMATCH SCORE"
        p = JobRightSource.parse_card(card)
        assert p["title"] == "Data Scientist"
        assert p["company"] == "Stripe"


class TestSlugs:
    @pytest.mark.parametrize("raw,expected", [
        ("AI/ML Engineer", "ai-ml-engineer"),
        ("Data Scientist - Machine Learning", "data-scientist-machine-learning"),
        ("Business Intelligence Analyst", "business-intelligence-analyst"),
        ("Data Analyst", "data-analyst"),
    ])
    def test_role_slug(self, raw, expected):
        assert slugify(raw) == expected

    @pytest.mark.parametrize("raw,expected", [
        ("Dallas, TX", "dallas-tx"),
        ("Remote", "united-states"),
        ("", "united-states"),
        ("Austin, TX", "austin-tx"),
    ])
    def test_location_slug(self, raw, expected):
        assert location_slug(raw) == expected


class TestScope:
    def test_source_never_requires_a_login(self):
        """robots.txt Disallows the personalised areas; we use public pages."""
        assert JobRightSource.requires_login is False

    def test_no_disallowed_paths_are_referenced(self):
        from agent.sources import jobright
        source = jobright.__file__
        with open(source, encoding="utf-8") as fh:
            body = fh.read()
        for path in ('"/matching', "'/matching", '"/jobs/recommend', '"/jobs/liked',
                     '"/jobs/profile'):
            assert path not in body, f"references a robots.txt Disallow: {path}"


class TestParallelDiscovery:
    """Sources run side by side, each browser source with its own tab.

    They previously ran in a for loop sharing one page, so the window jumped
    between sites and the pass took the sum of every source's time.
    """

    @pytest.mark.asyncio
    async def test_sources_run_concurrently(self, db, candidate, settings):
        import asyncio
        from agent.job_finder import JobFinder
        from agent.sources.base import JobSource

        started: list[str] = []
        finished: list[str] = []

        class SlowSource(JobSource):
            kind = "api"

            def __init__(self, name: str) -> None:
                self.name = name

            async def search(self, query, page=None):
                started.append(self.name)
                await asyncio.sleep(0.2)
                finished.append(self.name)
                return []

        finder = JobFinder(
            db=db, candidate=candidate, settings=settings,
            sources=[SlowSource(f"s{i}") for i in range(4)],
        )
        start = asyncio.get_event_loop().time()
        await finder.discover(titles=["Data Analyst"])
        elapsed = asyncio.get_event_loop().time() - start

        assert len(finished) == 4
        # Sequentially this is 0.8s; concurrently it is ~0.2s.
        assert elapsed < 0.6, f"sources did not overlap (took {elapsed:.2f}s)"

    @pytest.mark.asyncio
    async def test_one_failing_source_does_not_stop_the_others(
        self, db, candidate, settings
    ):
        from agent.job_finder import JobFinder
        from agent.sources.base import JobSource

        class Boom(JobSource):
            kind = "api"
            name = "boom"

            async def search(self, query, page=None):
                raise RuntimeError("upstream is down")

        class Fine(JobSource):
            kind = "api"
            name = "fine"

            async def search(self, query, page=None):
                return []

        finder = JobFinder(db=db, candidate=candidate, settings=settings,
                           sources=[Boom(), Fine()])
        report = await finder.discover(titles=["Data Analyst"])
        assert "fine" in report.per_source
        assert any("boom" in e for e in report.errors)


class TestLoginGrace:
    def test_captcha_is_never_waited_out(self):
        """A CAPTCHA says automation is unwelcome - we stop, we don't wait."""
        import inspect
        from agent import job_finder
        src = inspect.getsource(job_finder)
        captcha_block = src[src.index("except CaptchaDetected"):]
        assert "_wait_for_login" not in captcha_block.split("except ")[1]

    def test_grace_is_disabled_when_headless(self):
        """Nobody can sign in to a tab they cannot see."""
        import inspect
        from agent import orchestrator
        src = inspect.getsource(orchestrator)
        assert "if self.settings.browser_headless" in src


class TestBrowserSourceBounds:
    """A source must not be able to run for an hour.

    57 titles x 5 locations was 285 page loads per source, so discovery never
    finished and browser windows stayed open the whole time.
    """

    def test_plan_is_capped(self):
        from agent.sources.base import SearchQuery
        from agent.sources.jobright import JobRightSource

        query = SearchQuery(
            titles=[f"Title {i}" for i in range(57)],
            locations=[f"City {i}" for i in range(5)],
        )
        plan = JobRightSource().plan(query)
        assert len(plan) <= JobRightSource.max_searches
        assert len({loc for _, loc in plan}) <= JobRightSource.max_locations
        assert len({t for t, _ in plan}) <= JobRightSource.max_titles

    def test_breadth_is_spent_on_titles_not_locations(self):
        """The same job appears in nearby cities; an unsearched title cannot."""
        from agent.sources.base import SearchQuery
        from agent.sources.jobright import JobRightSource

        query = SearchQuery(
            titles=[f"Title {i}" for i in range(20)],
            locations=[f"City {i}" for i in range(10)],
        )
        plan = JobRightSource().plan(query)
        assert len({t for t, _ in plan}) > len({loc for _, loc in plan})

    def test_every_browser_source_has_a_time_budget(self):
        from agent.sources import REGISTRY
        from agent.sources.browser_board import BrowserJobSource

        for name, cls in REGISTRY.items():
            if issubclass(cls, BrowserJobSource):
                assert cls.time_budget_seconds > 0, f"{name} has no time budget"
                assert cls.max_searches > 0, f"{name} has no search cap"
