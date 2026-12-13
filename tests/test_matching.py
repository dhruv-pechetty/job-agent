"""Matching engine: hard-fail gates, weighting, labels, resume selection."""

from __future__ import annotations

import pytest

from agent.job_matcher import (
    DIMENSIONS, JobMatcher, _years_required, check_hard_requirements, label_for,
)
from agent.resume_selector import rank_resumes, select_resume
from database.models import Job


def _mk_job(*, company: str, description: str, title: str = "Data Analyst") -> Job:
    """Minimal job for hard-requirement checks."""
    return Job(
        id=1, company=company, title=title, location="Dallas, TX",
        url="https://example.com/job", source="test", description=description,
    )



class TestHardRequirements:
    """A high score must never override a hard failure."""

    def test_clean_internship_has_no_hard_fails(self, job, candidate, settings) -> None:
        fails, unknowns = check_hard_requirements(job, candidate, settings)
        assert fails == []

    def test_no_sponsorship_conflicts_with_needing_it(self, job, candidate, settings) -> None:
        job.description += " We are unable to sponsor visas now or in the future."
        fails, _ = check_hard_requirements(job, candidate, settings)
        assert any("sponsor" in f.lower() for f in fails)

    def test_citizenship_requirement_blocks_non_citizen(self, job, candidate, settings) -> None:
        job.description += " Applicants must be a U.S. citizen."
        fails, _ = check_hard_requirements(job, candidate, settings)
        assert any("citizenship" in f.lower() for f in fails)

    def test_clearance_requirement_blocks(self, job, candidate, settings) -> None:
        job.description += " Active TS/SCI security clearance required."
        fails, _ = check_hard_requirements(job, candidate, settings)
        assert any("clearance" in f.lower() for f in fails)

    def test_phd_requirement_blocks_masters_candidate(self, job, candidate, settings) -> None:
        job.description += " PhD in Computer Science required."
        fails, _ = check_hard_requirements(job, candidate, settings)
        assert any("phd" in f.lower() for f in fails)

    def test_far_excessive_experience_blocks(self, job, candidate, settings) -> None:
        job.description += " We need 10+ years of experience building ML systems."
        fails, _ = check_hard_requirements(job, candidate, settings)
        assert any("experience" in f.lower() for f in fails)

    def test_slightly_more_experience_is_only_an_unknown(self, job, candidate, settings) -> None:
        job.description += " Looking for 2 years of experience."
        fails, unknowns = check_hard_requirements(job, candidate, settings)
        assert fails == []
        assert any("years" in u.lower() for u in unknowns)

    def test_closed_posting_blocks(self, job, candidate, settings) -> None:
        job.description += " This position is closed and no longer accepting applications."
        fails, _ = check_hard_requirements(job, candidate, settings)
        assert any("closed" in f.lower() for f in fails)

    def test_inactive_job_blocks(self, job, candidate, settings) -> None:
        job.is_active = 0
        fails, _ = check_hard_requirements(job, candidate, settings)
        assert any("inactive" in f.lower() or "closed" in f.lower() for f in fails)

    def test_excluded_company_blocks(self, job, candidate, settings) -> None:
        settings.excluded_companies = ["Globex"]
        fails, _ = check_hard_requirements(job, candidate, settings)
        assert any("excluded" in f.lower() for f in fails)

    def test_unknown_authorization_is_an_unknown_not_a_pass(
        self, job, incomplete_candidate, settings
    ) -> None:
        fails, unknowns = check_hard_requirements(job, incomplete_candidate, settings)
        assert any("authorization" in u.lower() for u in unknowns)

    def test_unknown_sponsorship_against_no_sponsor_posting_is_unknown(
        self, job, incomplete_candidate, settings
    ) -> None:
        """We must not guess our way past a sponsorship restriction."""
        job.description += " We do not sponsor visas."
        fails, unknowns = check_hard_requirements(job, incomplete_candidate, settings)
        assert fails == [] or all("sponsor" not in f.lower() for f in fails)
        assert any("sponsorship" in u.lower() for u in unknowns)


class TestYearsParsing:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("8+ years of experience", 8),
            ("3-5 years experience required", 3),
            ("minimum 10 years of relevant experience", 10),
            # 0, not None: the posting states a requirement of none, which is
            # a fact worth having. None now means "the posting says nothing".
            ("no experience necessary", 0),
            ("", None),
            ("Data Analyst role with no stated requirements", None),
        ],
    )
    def test_parses_stated_year_requirements(self, text: str, expected) -> None:
        assert _years_required(text) == expected


class TestLabels:
    @pytest.mark.parametrize(
        "score,label",
        [(100, "EXCELLENT"), (90, "EXCELLENT"), (89, "VERY_STRONG"),
         (85, "VERY_STRONG"), (84, "GOOD"), (75, "GOOD"), (74.9, "SKIP"), (0, "SKIP")],
    )
    def test_bands(self, score: float, label: str) -> None:
        assert label_for(score) == label


class TestScoring:
    def test_weighted_total_uses_configured_weights(
        self, job, candidate, settings, fake_claude
    ) -> None:
        perfect = {dim: 100.0 for dim in DIMENSIONS}
        perfect["reasoning"] = "everything lines up"
        matcher = JobMatcher(candidate, settings, fake_claude(json_response=perfect))
        result = matcher.score(job)
        assert result.total == pytest.approx(100.0)
        assert result.label == "EXCELLENT"

    def test_hard_fail_forces_skip_label_despite_high_score(
        self, job, candidate, settings, fake_claude
    ) -> None:
        job.description += " Active security clearance required."
        perfect = {dim: 100.0 for dim in DIMENSIONS}
        matcher = JobMatcher(candidate, settings, fake_claude(json_response=perfect))
        result = matcher.score(job)
        assert result.hard_fails
        assert result.label == "SKIP"
        assert result.passes_hard_requirements is False

    def test_falls_back_to_heuristics_without_claude(
        self, job, candidate, settings, fake_claude
    ) -> None:
        matcher = JobMatcher(candidate, settings, fake_claude())
        result = matcher.score(job)
        assert 0 <= result.total <= 100
        assert "heuristic" in result.reasoning.lower()

    def test_claude_unknowns_are_carried_through(
        self, job, candidate, settings, fake_claude
    ) -> None:
        response = {dim: 80.0 for dim in DIMENSIONS}
        response["unknowns"] = ["Posting requires a certification not on file"]
        matcher = JobMatcher(candidate, settings, fake_claude(json_response=response))
        result = matcher.score(job)
        assert any("certification" in u for u in result.unknowns)

    def test_scores_are_clamped_to_range(
        self, job, candidate, settings, fake_claude
    ) -> None:
        response = {dim: 500.0 for dim in DIMENSIONS}
        matcher = JobMatcher(candidate, settings, fake_claude(json_response=response))
        assert matcher.score(job).total <= 100.0


class TestResumeSelection:
    def test_ai_job_picks_the_ai_resume(self, job, resumes) -> None:
        best = select_resume(resumes, job)
        assert best.name == "ai_ml_resume"

    def test_analytics_job_picks_the_analytics_resume(self, resumes) -> None:
        ba_job = Job(
            company="Initech", title="Business Analyst Intern",
            description="Build Tableau dashboards, SQL reporting and Excel models "
                        "for stakeholders. Requirements gathering.",
        )
        assert select_resume(resumes, ba_job).name == "business_analytics_resume"

    def test_ranking_is_ordered_and_complete(self, job, resumes) -> None:
        ranked = rank_resumes(resumes, job)
        assert len(ranked) == len(resumes)
        assert [m.score for m in ranked] == sorted((m.score for m in ranked), reverse=True)

    def test_no_resumes_returns_none(self, job) -> None:
        assert select_resume([], job) is None

    def test_matched_skills_are_reported(self, job, resumes) -> None:
        best = select_resume(resumes, job)
        assert "python" in best.matched_skills


class TestH1BSponsorScreening:
    """The candidate needs future sponsorship, so filing history matters."""

    def test_known_sponsor_passes_cleanly(self, candidate, settings):
        job = _mk_job(company="Amazon", description="Data Analyst. Python and SQL.")
        fails, unknowns = check_hard_requirements(job, candidate, settings)
        assert not any("H-1B" in f for f in fails)

    def test_unknown_employer_is_flagged_not_rejected_under_balanced(
        self, candidate, settings, monkeypatch
    ):
        # Absence from a dataset is not a refusal - most sponsors are small.
        monkeypatch.setitem(candidate.preferences, "h1b_policy", "balanced")
        job = _mk_job(company="Tiny Startup LLC", description="Data Analyst.")
        fails, unknowns = check_hard_requirements(job, candidate, settings)
        assert not any("H-1B" in f for f in fails)
        assert any("H-1B" in u for u in unknowns)

    def test_unknown_employer_is_rejected_under_strict(
        self, candidate, settings, monkeypatch
    ):
        monkeypatch.setitem(candidate.preferences, "h1b_policy", "strict")
        job = _mk_job(company="Tiny Startup LLC", description="Data Analyst.")
        fails, _ = check_hard_requirements(job, candidate, settings)
        assert any("H-1B" in f for f in fails)

    def test_explicit_refusal_beats_sponsor_history(self, candidate, settings):
        """A company that sponsors generally can still decline for one role."""
        job = _mk_job(
            company="Amazon",
            description="Data Analyst. We are unable to sponsor visas for this position.",
        )
        fails, _ = check_hard_requirements(job, candidate, settings)
        assert any("do not sponsor" in f for f in fails)

    def test_screening_is_skipped_when_no_sponsorship_needed(
        self, candidate, settings, monkeypatch
    ):
        monkeypatch.setitem(
            candidate.work_authorization, "requires_sponsorship_future", False
        )
        monkeypatch.setitem(candidate.preferences, "h1b_policy", "strict")
        job = _mk_job(company="Tiny Startup LLC", description="Data Analyst.")
        fails, _ = check_hard_requirements(job, candidate, settings)
        assert not any("H-1B" in f for f in fails)


class TestCompanyNameNormalisation:
    @pytest.mark.parametrize("raw,expected_match", [
        ("Amazon Web Services, Inc.", True),
        ("AMAZON.COM SERVICES LLC", True),
        ("Deloitte Consulting LLP", True),
        ("JPMorgan Chase & Co.", True),
        ("Completely Unknown Widgets Ltd", False),
    ])
    def test_lookup(self, raw, expected_match):
        from agent.h1b_sponsors import check_sponsor
        assert check_sponsor(raw).is_known_sponsor is expected_match

    def test_short_keys_do_not_match_greedily(self):
        """'ge' must not make every company starting with those letters a sponsor."""
        from agent.h1b_sponsors import check_sponsor
        assert not check_sponsor("General Mills").is_known_sponsor
        assert not check_sponsor("Genesis Home Care").is_known_sponsor


class TestSponsorshipRefusalPhrasings:
    """Missing a refusal means applying to a job that will reject the candidate.

    "cannot sponsor" was missed originally because the pattern required
    "to sponsor" - the word "to" is optional in real postings.
    """

    REFUSALS = [
        "We cannot sponsor visas for this position.",
        "We can't sponsor work visas.",
        "We can not sponsor at this time.",
        "Unable to sponsor at this time.",
        "We will not sponsor H-1B petitions.",
        "We won't sponsor visas.",
        "This role is not eligible for visa sponsorship.",
        "No visa sponsorship available.",
        "We do not offer sponsorship.",
        "Applicants must be authorized to work in the US without sponsorship.",
        "Sponsorship is not available for this role.",
        "US citizens only.",
        "We are not currently sponsoring.",
        "Ineligible for sponsorship.",
        "Candidates must not require sponsorship now or in the future.",
    ]

    WILLING = [
        "We are happy to sponsor visas for the right candidate.",
        "Visa sponsorship is available.",
        "We sponsor H-1B and green cards.",
        "We provide visa sponsorship for exceptional candidates.",
    ]

    @pytest.mark.parametrize("text", REFUSALS)
    def test_refusals_hard_fail(self, candidate, settings, text):
        job = _mk_job(company="Example Corp", description=f"Data Analyst. {text}")
        fails, _ = check_hard_requirements(job, candidate, settings)
        assert any("sponsor" in f.lower() for f in fails), f"missed refusal: {text!r}"

    @pytest.mark.parametrize("text", WILLING)
    def test_willingness_is_not_read_as_refusal(self, candidate, settings, text):
        job = _mk_job(company="Example Corp", description=f"Data Analyst. {text}")
        fails, _ = check_hard_requirements(job, candidate, settings)
        assert not any("do not sponsor" in f for f in fails), f"false positive: {text!r}"


class TestExperienceRequirementParsing:
    """The bar to clear is the lowest stated requirement, not the biggest number.

    Taking the maximum meant "0-3 years experience; candidates with 7+ years
    also considered" parsed as 7 and hard-failed - rejecting precisely the
    junior roles the candidate is looking for.
    """

    @pytest.mark.parametrize("text,expected", [
        ("0-1 years of experience required", 0),
        ("0-2 years of experience", 0),
        ("0-3 years of relevant experience", 0),
        ("0-5 years of experience", 0),
        ("0–3 years experience", 0),            # en dash
        ("1-3 years of experience", 1),
        ("2+ years of experience", 2),
        ("5+ years of experience", 5),
        ("Minimum 5 years experience required.", 5),
        ("At least 8 years of experience.", 8),
        ("Entry level. No experience required.", 0),
        ("New grad welcome", 0),
        ("Recent graduate role", 0),
        ("Junior Data Analyst. 2 years experience preferred.", 2),
        ("Early career program", 0),
        ("Summer internship. We need 10+ years of experience.", 10),
        ("No relevant text here", None),
    ])
    def test_parses_the_lowest_bar(self, text, expected):
        assert _years_required(text) == expected

    def test_an_alternative_senior_track_does_not_disqualify(self):
        assert _years_required(
            "0-3 years experience. Candidates with 7+ years also considered."
        ) == 0

    def test_junior_postings_are_not_hard_failed(self, candidate, settings):
        for phrasing in ["0-1 years", "0-2 years", "0-3 years", "0-5 years"]:
            job = _mk_job(
                company="Example Corp",
                description=f"Data Analyst. {phrasing} of experience. SQL and Python.",
            )
            fails, _ = check_hard_requirements(job, candidate, settings)
            assert not any("experience" in f for f in fails), (
                f"{phrasing!r} was rejected on experience"
            )

    def test_genuinely_senior_postings_still_fail(self, candidate, settings):
        job = _mk_job(
            company="Example Corp",
            description="Data Analyst. Minimum 10 years of experience required.",
        )
        fails, _ = check_hard_requirements(job, candidate, settings)
        assert any("experience" in f for f in fails)
