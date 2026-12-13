"""The autonomous-submission gate.

Fourteen conditions from the spec. Every one must hold before the agent may
submit without a human pressing APPROVE. If any fails, the application waits.

This module is pure and deterministic so the gate can be unit-tested exhaustively
- there is no model call anywhere in it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Sequence

from core.config import Settings
from database.models import Application, Job, JobScore, Resume


@dataclass
class GateResult:
    """Outcome of the submission gate."""

    allowed: bool
    passed: List[str] = field(default_factory=list)
    failed: List[str] = field(default_factory=list)

    @property
    def blocking_reasons(self) -> List[str]:
        return self.failed

    def checklist(self) -> List[tuple[str, bool]]:
        """(label, ok) pairs for the Telegram approval message."""
        return [(label, True) for label in self.passed] + [
            (label, False) for label in self.failed
        ]


def evaluate_submission_gate(
    *,
    settings: Settings,
    job: Job,
    application: Application,
    score: Optional[JobScore],
    resume: Optional[Resume],
    cover_letter_ok: bool,
    cover_letter_required: bool,
    unanswered_required_fields: Sequence[str],
    unresolved_questions: Sequence[str],
    truthfulness_passed: bool,
    truthfulness_findings: Sequence[str],
    work_authorization_known: bool,
    captcha_seen: bool,
    validation_errors: Sequence[str],
    already_submitted: bool,
    submitted_today: int,
    contradictions: Sequence[str] = (),
) -> GateResult:
    """Apply all fourteen autonomous-submission rules.

    Returns a :class:`GateResult` whose ``allowed`` is ``True`` only when every
    rule passes. The ``passed``/``failed`` lists double as the review checklist
    shown to the human.
    """
    passed: List[str] = []
    failed: List[str] = []

    def check(condition: bool, ok_label: str, fail_label: str) -> None:
        (passed if condition else failed).append(ok_label if condition else fail_label)

    # 1. Match score at or above threshold.
    score_value = score.match_score if score else (job.match_score or 0.0)
    check(
        score_value >= settings.min_match_score,
        f"Match threshold satisfied ({score_value:.0f}% >= {settings.min_match_score}%)",
        f"Match score {score_value:.0f}% is below your {settings.min_match_score}% threshold",
    )

    # 2. No hard requirement failure.
    hard_fails = score.hard_fail_list if score else []
    check(
        not hard_fails,
        "No hard requirement failures",
        "Hard requirement failure: " + "; ".join(hard_fails[:3]),
    )

    # 3. No unknown critical information.
    check(
        not unresolved_questions,
        "All application questions answered",
        f"{len(unresolved_questions)} question(s) unanswered: "
        + "; ".join(str(q)[:60] for q in unresolved_questions[:3]),
    )

    # 4. Work authorization / immigration known.
    check(
        work_authorization_known,
        "Work authorization answers verified",
        "Work authorization or sponsorship status is UNKNOWN",
    )

    # 5. No fabricated information.
    check(
        truthfulness_passed,
        "No fabricated information (truthfulness audit passed)",
        "Truthfulness audit failed: " + "; ".join(str(f)[:70] for f in truthfulness_findings[:2]),
    )

    # 6. A resume was selected.
    check(
        resume is not None,
        f"Resume selected ({resume.name})" if resume else "Resume selected",
        "No resume was selected for this application",
    )

    # 7. Cover letter generated when the form asks for one.
    check(
        cover_letter_ok or not cover_letter_required,
        "Cover letter generated" if cover_letter_required else "Cover letter not required",
        "Cover letter is required but was not generated",
    )

    # 8. Required fields all filled.
    check(
        not unanswered_required_fields,
        "Required fields completed",
        f"{len(unanswered_required_fields)} required field(s) empty: "
        + ", ".join(str(f)[:40] for f in unanswered_required_fields[:4]),
    )

    # 9. Not previously submitted.
    check(
        not already_submitted,
        "No duplicate application",
        "This job has already been applied to",
    )

    # 10. Job still active.
    check(
        bool(job.is_active),
        "Job posting is still active",
        "Job posting is closed or inactive",
    )

    # 11. Job meets configured preferences (exclusions).
    preference_conflict = _preference_conflict(settings, job)
    check(
        preference_conflict is None,
        "Job matches your configured preferences",
        preference_conflict or "Job conflicts with your preferences",
    )

    # 12. No CAPTCHA / security challenge.
    check(
        not captcha_seen,
        "No CAPTCHA or security challenge",
        "A CAPTCHA or security challenge was detected",
    )

    # 13. No suspicious application behaviour (form validation errors).
    check(
        not validation_errors,
        "Form reports no validation errors",
        "Form validation errors: " + "; ".join(str(e)[:60] for e in validation_errors[:3]),
    )

    # 14. No contradictory candidate information.
    check(
        not contradictions,
        "No contradictory information",
        "Contradictory information: " + "; ".join(str(c)[:60] for c in contradictions[:2]),
    )

    # Daily cap is a separate throttle, not one of the fourteen, but it still
    # blocks an autonomous submission.
    check(
        submitted_today < settings.max_daily_applications,
        f"Under the daily cap ({submitted_today}/{settings.max_daily_applications})",
        f"Daily application cap reached ({submitted_today}/{settings.max_daily_applications})",
    )

    return GateResult(allowed=not failed, passed=passed, failed=failed)


def _preference_conflict(settings: Settings, job: Job) -> Optional[str]:
    """Whether the job violates an explicit exclusion."""
    company = (job.company or "").lower()
    for excluded in settings.excluded_companies:
        if excluded.lower() in company:
            return f"'{job.company}' is on your excluded companies list"
    title = (job.title or "").lower()
    for excluded in settings.excluded_roles:
        if excluded.lower() in title:
            return f"Role matches your excluded role '{excluded}'"
    return None


def may_submit_now(settings: Settings, gate: GateResult) -> tuple[bool, str]:
    """Decide whether to submit, wait for approval, or refuse outright.

    Order matters: test mode overrides everything, then explicit approval
    requirements, then the autonomous gate.
    """
    if settings.test_mode:
        return False, "TEST_MODE is on - the agent never submits."
    if settings.require_approval or not settings.auto_submit:
        return False, "Waiting for your approval (AUTO_SUBMIT is off)."
    if not gate.allowed:
        return False, "Autonomous submission blocked: " + "; ".join(gate.failed[:3])
    return True, "All autonomous submission rules satisfied."
