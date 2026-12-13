"""Question engine: resolution order, sensitive gating, option fitting."""

from __future__ import annotations

import pytest

from agent.question_engine import (
    CONFIDENCE_FLOOR, QuestionEngine, Resolution, classify, is_prose_question,
)
from database.database import Database


@pytest.fixture
def engine(candidate, db: Database, fake_claude) -> QuestionEngine:
    return QuestionEngine(candidate, db, claude=fake_claude())


class TestClassification:
    @pytest.mark.parametrize(
        "question,category",
        [
            ("Are you legally authorized to work in the US?", "work_authorization"),
            ("Will you now or in the future require sponsorship?", "sponsorship"),
            ("Have you ever been convicted of a felony?", "criminal_history"),
            ("Do you have a disability?", "disability"),
            ("Are you a protected veteran?", "veteran_status"),
            ("What is your race/ethnicity?", "demographics"),
            ("What is your current salary?", "salary_history"),
            ("I certify the information is accurate", "legal"),
        ],
    )
    def test_sensitive_categories_are_detected(self, question: str, category: str) -> None:
        found, sensitive = classify(question)
        assert found == category
        assert sensitive is True

    def test_ordinary_questions_are_not_sensitive(self) -> None:
        assert classify("What is your email address?") == (None, False)

    @pytest.mark.parametrize(
        "question,is_prose",
        [
            ("Why do you want to work at our company?", True),
            ("Tell us about a project you are proud of", True),
            ("Email", False),
            ("Phone number", False),
        ],
    )
    def test_prose_detection(self, question: str, is_prose: bool) -> None:
        assert is_prose_question(question) is is_prose


class TestProfileResolution:
    @pytest.mark.parametrize(
        "question,expected",
        [
            ("What is your full name?", "Jordan Rivera"),
            ("First Name *", "Jordan"),
            ("Last Name", "Rivera"),
            ("Email address", "jordan.rivera@example.edu"),
            ("Phone", "+1-555-0142"),
            ("What is your expected graduation date?", "2027-05"),
            ("What is your GPA?", "3.8"),
            ("School", "Northeastern University"),
            ("Field of study", "Business Analytics"),
            ("Earliest start date", "2026-06-01"),
        ],
    )
    def test_reads_verified_profile_fields(
        self, engine: QuestionEngine, question: str, expected: str
    ) -> None:
        verdict = engine.answer(question)
        assert verdict.resolution is Resolution.ANSWER
        assert verdict.answer == expected
        assert verdict.source == "profile"

    def test_missing_profile_field_escalates(self, engine: QuestionEngine) -> None:
        verdict = engine.answer("What is your preferred pronoun?")
        assert verdict.resolution is Resolution.ASK_HUMAN


class TestSensitiveGating:
    """Immigration, criminal history and friends are never inferred."""

    def test_sponsorship_without_a_verified_answer_escalates(
        self, engine: QuestionEngine
    ) -> None:
        verdict = engine.answer(
            "Will you now or in the future require sponsorship?", options=["Yes", "No"]
        )
        assert verdict.resolution is Resolution.ASK_HUMAN
        assert verdict.is_sensitive is True
        assert verdict.confidence == 0.0

    def test_criminal_history_escalates(self, engine: QuestionEngine) -> None:
        verdict = engine.answer(
            "Have you ever been convicted of a felony?", options=["Yes", "No"]
        )
        assert verdict.resolution is Resolution.ASK_HUMAN
        assert verdict.category == "criminal_history"

    def test_exact_verified_answer_is_used_even_when_sensitive(
        self, engine: QuestionEngine, db: Database
    ) -> None:
        db.add_candidate_answer(
            "Are you legally authorized to work in the United States?", "Yes",
            category="work_authorization", is_sensitive=True,
        )
        verdict = engine.answer("Are you authorized to work in the U.S.?", options=["Yes", "No"])
        assert verdict.resolution is Resolution.ANSWER
        assert verdict.answer == "Yes"
        assert verdict.confidence == 1.0

    def test_a_fuzzy_match_is_not_good_enough_for_a_sensitive_question(
        self, engine: QuestionEngine, db: Database
    ) -> None:
        db.add_candidate_answer("Do you need sponsorship to work here?", "No",
                                category="sponsorship", is_sensitive=True)
        verdict = engine.answer(
            "Will you now or in the future require visa sponsorship for employment?",
            options=["Yes", "No"],
        )
        assert verdict.resolution is Resolution.ASK_HUMAN

    def test_never_answers_to_make_the_candidate_eligible(
        self, engine: QuestionEngine, db: Database
    ) -> None:
        """The stored answer wins even when it disqualifies the candidate."""
        db.add_candidate_answer(
            "Will you now or in the future require sponsorship for employment visa status?",
            "Yes", category="sponsorship", is_sensitive=True,
        )
        verdict = engine.answer(
            "Will you now or in the future require sponsorship for employment visa status?",
            options=["Yes", "No"],
        )
        assert verdict.answer == "Yes"


class TestOptionFitting:
    def test_answer_is_mapped_onto_the_option_list(
        self, engine: QuestionEngine, db: Database
    ) -> None:
        db.add_candidate_answer("Highest degree?", "Master's")
        verdict = engine.answer(
            "Highest degree?", options=["Bachelor's Degree", "Master's Degree", "PhD"]
        )
        assert verdict.answer == "Master's Degree"

    def test_yes_maps_to_a_yes_variant(self, engine: QuestionEngine, db: Database) -> None:
        db.add_candidate_answer("Are you over 18?", "Yes")
        verdict = engine.answer("Are you over 18?", options=["Yes, I am", "No, I am not"])
        assert verdict.answer == "Yes, I am"

    def test_unmappable_answer_escalates_rather_than_guessing(
        self, engine: QuestionEngine, db: Database
    ) -> None:
        db.add_candidate_answer("Preferred office?", "Boston")
        verdict = engine.answer("Preferred office?", options=["London", "Berlin", "Tokyo"])
        assert verdict.resolution is Resolution.ASK_HUMAN
        assert "Boston" in verdict.reason


class TestProseGeneration:
    def test_open_questions_are_routed_to_generation(self, engine: QuestionEngine) -> None:
        verdict = engine.answer(
            "Why do you want to work at our company?", field_type="textarea"
        )
        assert verdict.resolution is Resolution.GENERATE
        assert verdict.confidence >= CONFIDENCE_FLOOR

    def test_generation_returns_none_without_claude(self, engine: QuestionEngine, job) -> None:
        assert engine.generate_prose("Why us?", job) is None

    def test_insufficient_information_is_not_treated_as_an_answer(
        self, candidate, db: Database, fake_claude, job
    ) -> None:
        engine = QuestionEngine(
            candidate, db, claude=fake_claude(text_response="INSUFFICIENT_INFORMATION")
        )
        assert engine.generate_prose("Why us?", job) is None


class TestEmptyInput:
    def test_blank_question_escalates(self, engine: QuestionEngine) -> None:
        assert engine.answer("").resolution is Resolution.ASK_HUMAN


class TestImmigrationQuestionsNeverLeakProfileFields:
    """Regression: 'United States' contains 'state'.

    An unanchored ``state|province`` resolver answered "Are you a permanent
    resident of the United States?" with the candidate's state of residence -
    a confident, wrong answer to an immigration question.
    """

    @pytest.mark.parametrize("question", [
        "Are you a permanent resident of the United States?",
        "Do you hold a green card?",
        "Are you a lawful permanent resident?",
        "Are you a citizen of the United States?",
        "What is your citizenship status in the United States?",
    ])
    def test_immigration_questions_are_never_answered_with_a_us_state(
        self, engine, candidate, question
    ):
        result = engine.answer(question)
        leaked = {
            candidate.get("profile.location.state"),
            candidate.get("profile.location.city"),
            candidate.location_string,
        } - {None}
        assert result.answer not in leaked, (
            f"{question!r} was answered with a location: {result.answer!r}"
        )

    @pytest.mark.parametrize("question", [
        "Are you a permanent resident of the United States?",
        "Do you hold a green card?",
        "Are you a US citizen?",
    ])
    def test_citizenship_questions_are_classified_sensitive(self, question):
        category, sensitive = classify(question)
        assert sensitive, f"{question!r} classified as {category}, not sensitive"

    def test_genuine_state_questions_still_resolve(self, engine, candidate):
        expected = candidate.get("profile.location.state")
        assert engine.answer("What state do you live in?").answer == expected
        assert engine.answer("State/Province").answer == expected
