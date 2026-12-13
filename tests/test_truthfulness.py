"""Truthfulness audit: what counts as a fabrication."""

from __future__ import annotations

import pytest

from agent.truthfulness import audit_form_values, audit_text
from database.models import Job


@pytest.fixture
def globex() -> Job:
    return Job(company="Globex", title="AI Engineer Intern")


class TestTruthfulText:
    def test_text_grounded_in_verified_data_passes(self, candidate, globex) -> None:
        text = (
            "At Meridian Systems I built a Python pipeline that reduced manual "
            "reporting time by 30%. I work in Python, SQL and PyTorch, and built "
            "a retrieval-augmented document assistant using LangChain."
        )
        assert audit_text(text, candidate, job=globex, use_claude=False).passed

    def test_motivation_and_opinion_are_not_claims(self, candidate, globex) -> None:
        text = "The work described here lines up with what I want to build next."
        assert audit_text(text, candidate, job=globex, use_claude=False).passed


class TestFabrications:
    def test_invented_metric_blocks(self, candidate, globex) -> None:
        result = audit_text(
            "I increased revenue by 250% in my first quarter.",
            candidate, job=globex, use_claude=False,
        )
        assert not result.passed
        assert any(f.kind == "invented_metric" for f in result.blocking)

    def test_claimed_conversation_with_the_company_blocks(self, candidate, globex) -> None:
        result = audit_text(
            "I spoke with your hiring manager last week about this role.",
            candidate, job=globex, use_claude=False,
        )
        assert not result.passed
        assert any(f.kind == "fabricated_relationship" for f in result.blocking)

    def test_claimed_referral_blocks(self, candidate, globex) -> None:
        result = audit_text(
            "I was referred by a friend on your platform team.",
            candidate, job=globex, use_claude=False,
        )
        assert not result.passed

    def test_invented_leadership_scope_blocks(self, candidate, globex) -> None:
        result = audit_text(
            "I led a team of engineers on this project.",
            candidate, job=globex, use_claude=False,
        )
        assert not result.passed
        assert any(f.kind == "unsupported_claim" for f in result.blocking)

    def test_unknown_employer_is_warned(self, candidate, globex) -> None:
        result = audit_text(
            "During my time at Initech I built data pipelines.",
            candidate, job=globex, use_claude=False,
        )
        assert any(f.kind == "unrecognized_organization" for f in result.warnings)

    def test_the_hiring_company_is_not_an_unknown_employer(self, candidate, globex) -> None:
        result = audit_text(
            "The systems work at Globex is what interests me.",
            candidate, job=globex, use_claude=False,
        )
        assert not any(f.kind == "unrecognized_organization" for f in result.findings)

    def test_verified_metric_is_allowed(self, candidate, globex) -> None:
        result = audit_text(
            "I reduced manual reporting time by 30%.",
            candidate, job=globex, use_claude=False,
        )
        assert result.passed


class TestFormValueAudit:
    def test_matching_identity_fields_pass(self, candidate) -> None:
        values = {
            "first_name": "Jordan", "last_name": "Rivera",
            "email": "jordan.rivera@example.edu", "phone": "+1-555-0142",
        }
        assert audit_form_values(values, candidate).passed

    def test_wrong_email_blocks(self, candidate) -> None:
        result = audit_form_values({"email": "someone.else@example.com"}, candidate)
        assert not result.passed
        assert any(f.kind == "identity_mismatch" for f in result.blocking)

    def test_wrong_graduation_date_blocks(self, candidate) -> None:
        result = audit_form_values({"graduation_date": "2025-12"}, candidate)
        assert not result.passed
        assert any(f.kind == "education_mismatch" for f in result.blocking)

    def test_correct_graduation_date_passes(self, candidate) -> None:
        assert audit_form_values({"graduation_date": "2027-05"}, candidate).passed

    def test_phone_reformatting_is_tolerated(self, candidate) -> None:
        assert audit_form_values({"phone": "+1 (555) 0142"}, candidate).passed
