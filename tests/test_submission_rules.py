"""The autonomous-submission gate: all fourteen rules, plus the mode ladder."""

from __future__ import annotations

import json

import pytest

from agent.submission_rules import evaluate_submission_gate, may_submit_now
from database.models import Application, Job, JobScore, Resume


@pytest.fixture
def clean(settings, job) -> dict:
    """Arguments for an application that should pass every rule."""
    return dict(
        settings=settings,
        job=job,
        application=Application(id=12, job_id=1),
        score=JobScore(job_id=1, match_score=91.0, hard_fails=json.dumps([])),
        resume=Resume(id=1, name="ai_ml_resume"),
        cover_letter_ok=True,
        cover_letter_required=True,
        unanswered_required_fields=[],
        unresolved_questions=[],
        truthfulness_passed=True,
        truthfulness_findings=[],
        work_authorization_known=True,
        captcha_seen=False,
        validation_errors=[],
        already_submitted=False,
        submitted_today=3,
    )


class TestGatePasses:
    def test_a_clean_application_passes_every_rule(self, clean) -> None:
        gate = evaluate_submission_gate(**clean)
        assert gate.allowed
        assert gate.failed == []
        assert len(gate.passed) >= 14

    def test_checklist_is_produced_for_the_approval_message(self, clean) -> None:
        checklist = evaluate_submission_gate(**clean).checklist()
        assert all(ok for _, ok in checklist)


class TestEachRuleBlocks:
    @pytest.mark.parametrize("override,fragment", [
        ({"score": JobScore(job_id=1, match_score=60.0, hard_fails="[]")}, "below"),
        ({"score": JobScore(job_id=1, match_score=95.0,
                            hard_fails=json.dumps(["Requires US citizenship"]))}, "Hard requirement"),
        ({"unresolved_questions": ["Do you need sponsorship?"]}, "unanswered"),
        ({"work_authorization_known": False}, "UNKNOWN"),
        ({"truthfulness_passed": False, "truthfulness_findings": ["invented metric"]},
         "Truthfulness"),
        ({"resume": None}, "resume"),
        ({"cover_letter_ok": False}, "Cover letter"),
        ({"unanswered_required_fields": ["Phone"]}, "required field"),
        ({"already_submitted": True}, "already been applied"),
        ({"captcha_seen": True}, "CAPTCHA"),
        ({"validation_errors": ["Email is invalid"]}, "validation errors"),
        ({"contradictions": ["Two different graduation dates"]}, "Contradictory"),
        ({"submitted_today": 25}, "cap"),
    ])
    def test_rule_blocks_submission(self, clean, override: dict, fragment: str) -> None:
        gate = evaluate_submission_gate(**{**clean, **override})
        assert not gate.allowed
        assert any(fragment.lower() in f.lower() for f in gate.failed), gate.failed

    def test_inactive_job_blocks(self, clean, job) -> None:
        job.is_active = 0
        gate = evaluate_submission_gate(**{**clean, "job": job})
        assert not gate.allowed
        assert any("active" in f.lower() or "closed" in f.lower() for f in gate.failed)

    def test_excluded_company_blocks(self, clean, settings, job) -> None:
        settings.excluded_companies = ["Globex"]
        gate = evaluate_submission_gate(**{**clean, "settings": settings})
        assert not gate.allowed
        assert any("excluded" in f.lower() for f in gate.failed)


class TestScoreCannotOverrideHardFail:
    def test_a_98_percent_match_with_a_hard_fail_is_still_refused(self, clean) -> None:
        gate = evaluate_submission_gate(**{
            **clean,
            "score": JobScore(job_id=1, match_score=98.0,
                              hard_fails=json.dumps(["Requires a PhD"])),
        })
        assert not gate.allowed


class TestModeLadder:
    def test_test_mode_refuses_even_a_perfect_gate(self, clean, settings) -> None:
        settings.test_mode = True
        gate = evaluate_submission_gate(**clean)
        allowed, reason = may_submit_now(settings, gate)
        assert allowed is False
        assert "TEST_MODE" in reason

    def test_approval_required_blocks_autonomous_submission(self, clean, settings) -> None:
        settings.test_mode = False
        settings.require_approval = True
        settings.auto_submit = True
        allowed, reason = may_submit_now(settings, evaluate_submission_gate(**clean))
        assert allowed is False
        assert "approval" in reason.lower()

    def test_auto_submit_off_blocks(self, clean, settings) -> None:
        settings.test_mode = False
        settings.require_approval = False
        settings.auto_submit = False
        allowed, _ = may_submit_now(settings, evaluate_submission_gate(**clean))
        assert allowed is False

    def test_fully_unlocked_and_clean_gate_allows_submission(self, clean, settings) -> None:
        settings.test_mode = False
        settings.require_approval = False
        settings.auto_submit = True
        gate = evaluate_submission_gate(**{**clean, "settings": settings})
        allowed, reason = may_submit_now(settings, gate)
        assert allowed is True
        assert "satisfied" in reason

    def test_unlocked_but_failing_gate_still_blocks(self, clean, settings) -> None:
        settings.test_mode = False
        settings.require_approval = False
        settings.auto_submit = True
        gate = evaluate_submission_gate(**{
            **clean, "settings": settings, "work_authorization_known": False,
        })
        allowed, reason = may_submit_now(settings, gate)
        assert allowed is False
        assert "blocked" in reason.lower()
