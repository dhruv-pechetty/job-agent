"""Drives one application from READY to a terminal state.

The whole sequence from the spec lives here:

    navigate -> classify -> discover fields -> map to verified data -> fill
    -> upload resume -> upload cover letter -> answer questions
    -> validate -> audit -> gate -> approve -> submit -> verify -> record

Three things this class will not do, anywhere:

* fill a field with information that is not traceable to verified candidate
  data (it asks the human instead),
* click submit without either an explicit approval or every autonomous rule
  passing,
* assume a submission succeeded because the click did not error.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from core.config import LOG_DIR, Settings, get_settings
from core.errors import (
    AuthenticationRequired,
    CaptchaDetected,
    FabricationError,
    PermanentError,
    TransientError,
)
from core.logging_setup import get_logger, log_event
from core.states import AppState
from agent.candidate import CandidateProfile
from agent.cover_letter import CoverLetterWriter
from agent.claude_client import ClaudeClient
from agent.question_engine import QuestionEngine, Resolution
from agent.resume_selector import select_resume
from agent.state_manager import ApprovalDecision, StateManager
from agent.submission_rules import GateResult, evaluate_submission_gate, may_submit_now
from agent.truthfulness import audit_form_values, audit_text
from browser.browser_manager import BrowserManager
from browser.detectors import PageKind
from browser.form_fields import FormField
from browser.playwright_worker import PlaywrightWorker, SubmissionResult
from browser.site_adapters import get_adapter
from database.database import Database
from database.models import Application, ApplicationQuestion, CoverLetter, Job, Resume
from telegram import notifications
from telegram.notifications import NotificationType, Notifier

log = get_logger(__name__)

SCREENSHOT_DIR = LOG_DIR / "screenshots"

#: How long a worker blocks waiting on a human before releasing the slot. The
#: application stays in WAITING_FOR_USER and is picked back up when answered.
HUMAN_WAIT_SECONDS = 900.0


@dataclass
class ApplicationOutcome:
    """What happened to one application."""

    application_id: int
    final_state: AppState
    submitted: bool = False
    confirmation_id: Optional[str] = None
    reason: str = ""
    gate: Optional[GateResult] = None

    def __str__(self) -> str:  # pragma: no cover - display only
        return f"Application #{self.application_id} -> {self.final_state.value}: {self.reason}"


def source_is_applyable(source_name: str) -> bool:
    """Whether jobs from this source expose a form the browser can drive."""
    from agent.sources import REGISTRY

    cls = REGISTRY.get((source_name or "").lower())
    return getattr(cls, "applyable", True) if cls else True


class ApplicationAgent:
    """Applies to one job at a time."""

    def __init__(
        self,
        db: Database,
        candidate: CandidateProfile,
        state: StateManager,
        browser: BrowserManager,
        notifier: Notifier,
        *,
        settings: Optional[Settings] = None,
        claude: Optional[ClaudeClient] = None,
    ) -> None:
        self.db = db
        self.candidate = candidate
        self.state = state
        self.browser = browser
        self.notifier = notifier
        self.settings = settings or get_settings()
        self.claude = claude
        self.questions = QuestionEngine(candidate, db, claude=claude)
        self.letters = CoverLetterWriter(candidate, claude=claude)

    # ================================================================== #
    async def apply(self, application_id: int) -> ApplicationOutcome:
        """Run the full application flow for one application."""
        app = self.db.get_application(application_id)
        if app is None:
            raise ValueError(f"No application {application_id}")
        job = self.db.get_job(app.job_id)
        if job is None:
            raise ValueError(f"Application {application_id} points at a missing job")

        # Duplicate guard - the last line of defence before we touch a browser.
        if app.status == AppState.SUBMITTED.value:
            return ApplicationOutcome(
                application_id, AppState.SUBMITTED, submitted=True,
                reason="Already submitted; not applying again",
            )

        log.info("=== Applying: %s (application #%s) ===", job.summary(), application_id)
        if app.status != AppState.APPLYING.value:
            app = self.db.transition_application(application_id, AppState.APPLYING)
        self.db.increment_attempt(application_id)

        try:
            return await self._run(app, job)
        except CaptchaDetected as exc:
            return await self._park_captcha(application_id, job, str(exc))
        except AuthenticationRequired as exc:
            return await self._park_auth(application_id, job, str(exc))
        except TransientError as exc:
            # Safe to retry: the orchestrator will re-queue it.
            log.warning("Transient failure on #%s: %s", application_id, exc)
            self.db.transition_application(
                application_id, AppState.READY, error=str(exc)[:400],
                note=f"Transient failure, will retry: {exc}",
            )
            return ApplicationOutcome(
                application_id, AppState.READY, reason=f"Transient failure: {exc}"
            )
        except PermanentError as exc:
            log.error("Permanent failure on #%s: %s", application_id, exc)
            self.db.transition_application(
                application_id, AppState.FAILED, error=str(exc)[:400]
            )
            await self.notifier.send(
                NotificationType.APPLICATION_FAILED,
                notifications.application_failed(job, application_id, str(exc)),
                application_id=application_id,
            )
            return ApplicationOutcome(application_id, AppState.FAILED, reason=str(exc))
        except Exception as exc:  # noqa: BLE001 - never let one application kill the run
            log.exception("Unexpected failure on #%s", application_id)
            self.db.transition_application(
                application_id, AppState.FAILED, error=str(exc)[:400]
            )
            await self.notifier.send(
                NotificationType.APPLICATION_FAILED,
                notifications.application_failed(job, application_id, str(exc)),
                application_id=application_id,
            )
            return ApplicationOutcome(application_id, AppState.FAILED, reason=str(exc))

    # ================================================================== #
    async def _run(self, app: Application, job: Job) -> ApplicationOutcome:
        application_id = app.id  # type: ignore[assignment]
        assert application_id is not None

        # ---- 0. Can this source even be applied to? ------------------
        # Aggregators put the apply button behind their own login, so driving a
        # browser at their listing page can only ever fail. Hand the posting to
        # the human with a link instead of burning a browser session and then
        # reporting a failure that was never going to go otherwise.
        if not source_is_applyable(job.source):
            log.info("%s is a discovery-only source - handing #%s to you",
                     job.source, application_id)
            self.db.transition_application(
                application_id, AppState.MANUAL_APPLY,
                note=f"{job.source} does not expose an application form", force=True,
            )
            await self.notifier.send(
                NotificationType.HUMAN_INPUT_REQUIRED,
                f"GOOD MATCH - APPLY YOURSELF\n\n"
                f"Company:  {job.company}\n"
                f"Position: {job.title}\n"
                f"Location: {job.location or 'not stated'}\n"
                f"Match:    {job.match_score:.0f}%\n\n"
                f"{job.description or ''}\n\n"
                f"{job.best_url}\n\n"
                f"I found this on {job.source}, which keeps its apply button behind "
                "a login, so I cannot submit it for you. The link above opens the "
                "posting.",
                application_id=application_id,
            )
            return ApplicationOutcome(
                application_id, AppState.MANUAL_APPLY,
                reason=f"{job.source} has no application form to drive",
            )

        # ---- 1. Choose the resume ------------------------------------
        resume = await self._choose_resume(app, job)

        async with self.browser.page() as page:
            worker = PlaywrightWorker(page, timeout_ms=self.settings.browser_timeout_ms)

            # ---- 2. Navigate and classify ----------------------------
            detection = await worker.navigate(job.best_url)
            if detection.kind is PageKind.CLOSED:
                self.db.mark_job_inactive(job.id)  # type: ignore[arg-type]
                self.db.transition_application(
                    application_id, AppState.SKIPPED, note="Posting is closed", force=True
                )
                return ApplicationOutcome(
                    application_id, AppState.SKIPPED, reason="Posting is closed"
                )

            await self.notifier.send(
                NotificationType.APPLICATION_STARTED,
                notifications.application_started(job, resume.name if resume else "none"),
                application_id=application_id, silent=True,
            )

            # ---- 3. Open the form ------------------------------------
            adapter = get_adapter(job.best_url, await page.content())
            log.info("Using %s adapter", adapter.name)
            await adapter.before_fill(worker)

            if not await adapter.open_application_form(worker):
                raise PermanentError(
                    f"Could not find an application form at {job.best_url}. "
                    "The posting may apply through a different route."
                )

            # ---- 4-9. Fill every step of the form --------------------
            filled_values: Dict[str, str] = {}
            unresolved: List[str] = []
            cover_letter_required = False
            cover_letter: Optional[CoverLetter] = None

            max_steps = 8 if adapter.multi_step else 1
            for step in range(max_steps):
                await worker.guard()
                fields = await worker.discover()
                if not fields:
                    break
                log.info("Step %d: %d fields", step + 1, len(fields))

                step_letter_required = any(f.wants_cover_letter() for f in fields)
                if step_letter_required and cover_letter is None:
                    cover_letter_required = True
                    cover_letter = await self._prepare_cover_letter(app, job, resume)

                step_unresolved = await self._fill_step(
                    worker, fields, app, job, resume, cover_letter, filled_values
                )
                unresolved.extend(step_unresolved)

                if not adapter.multi_step:
                    break
                if not await adapter.advance_step(worker):
                    break

            self.db.update_application(application_id, form_snapshot=filled_values)

            # ---- 10. Validation errors -------------------------------
            validation_errors = await worker.validation_errors()
            if validation_errors:
                log.warning("Form reports validation errors: %s", validation_errors[:3])

            # ---- 11. Review: truthfulness + the submission gate ------
            gate = await self._review(
                app, job, resume, cover_letter,
                unresolved=unresolved,
                validation_errors=validation_errors,
                cover_letter_required=cover_letter_required,
                filled_values=filled_values,
                fields_snapshot=await worker.discover(),
            )

            # ---- 12. Approval ----------------------------------------
            app = self.db.transition_application(application_id, AppState.READY_FOR_APPROVAL)
            decision = await self._seek_approval(app, job, resume, gate, cover_letter_required)

            if decision is None:
                return ApplicationOutcome(
                    application_id, AppState.READY_FOR_APPROVAL, gate=gate,
                    reason="Waiting for your approval",
                )
            if decision is ApprovalDecision.SKIP:
                self.db.transition_application(
                    application_id, AppState.REJECTED, note="You skipped this application"
                )
                return ApplicationOutcome(
                    application_id, AppState.REJECTED, gate=gate, reason="Skipped by you"
                )

            # ---- 13-15. Submit and verify ----------------------------
            return await self._submit(worker, app, job, gate)

    # ================================================================== #
    # Steps
    # ================================================================== #
    async def _choose_resume(self, app: Application, job: Job) -> Optional[Resume]:
        """Pick and record the best resume for this job."""
        resumes = self.db.list_resumes()
        match = select_resume(resumes, job)
        if match is None:
            raise PermanentError(
                "No resumes are loaded. Put your resume files in candidate/resumes/ "
                "and run scripts/initialize.py."
            )
        self.db.update_application(app.id, resume_id=match.resume.id)  # type: ignore[arg-type]
        self.db.record_event(
            "RESUME_SELECTED", f"{match.name} ({match.score:.0f}%)",
            application_id=app.id, job_id=job.id,
            metadata={"components": match.components},
        )
        log_event("RESUME_SELECTED", f"{match.name} {match.score:.0f}%",
                  application_id=app.id, job_id=job.id)
        return match.resume

    # ------------------------------------------------------------------ #
    async def _prepare_cover_letter(
        self, app: Application, job: Job, resume: Optional[Resume]
    ) -> Optional[CoverLetter]:
        """Generate, audit and persist a cover letter."""
        try:
            generated = self.letters.generate(
                job, application_id=app.id, resume=resume  # type: ignore[arg-type]
            )
        except FabricationError as exc:
            log.error("Cover letter refused: %s", exc)
            return None

        if not generated.passed_audit:
            log.error(
                "Cover letter failed the truthfulness audit; not attaching it:\n%s",
                generated.audit.summary(),
            )
            self.db.record_event(
                "COVER_LETTER_REJECTED", generated.audit.summary()[:500],
                application_id=app.id, job_id=job.id,
            )
            return None

        stored = self.db.save_cover_letter(
            CoverLetter(
                application_id=app.id, job_id=job.id,
                file_path=str(generated.txt_path) if generated.txt_path else None,
                pdf_path=str(generated.pdf_path) if generated.pdf_path else None,
                body=generated.body, model=generated.model, audit_passed=1,
                audit_notes=generated.audit.summary()[:1000],
            )
        )
        self.db.update_application(app.id, cover_letter_id=stored.id)  # type: ignore[arg-type]
        log_event("COVER_LETTER_GENERATED", job.summary(), application_id=app.id, job_id=job.id)
        return stored

    # ------------------------------------------------------------------ #
    async def _fill_step(
        self,
        worker: PlaywrightWorker,
        fields: Sequence[FormField],
        app: Application,
        job: Job,
        resume: Optional[Resume],
        cover_letter: Optional[CoverLetter],
        filled_values: Dict[str, str],
    ) -> List[str]:
        """Fill one page of the form. Returns questions we could not resolve."""
        unresolved: List[str] = []

        for form_field in fields:
            # --- file uploads ----------------------------------------
            if form_field.is_file_upload:
                await self._handle_upload(worker, form_field, resume, cover_letter, filled_values)
                continue

            # Skip anything already populated by the site.
            if form_field.current_value and form_field.field_type not in {"checkbox", "radio"}:
                filled_values[form_field.question_text] = form_field.current_value
                continue

            question_text = form_field.question_text
            verdict = self.questions.answer(
                question_text,
                options=form_field.options or None,
                field_type=form_field.field_type,
                job=job,
            )

            record = self.db.record_question(
                ApplicationQuestion(
                    application_id=app.id,  # type: ignore[arg-type]
                    question=question_text,
                    field_selector=form_field.selector,
                    field_type=form_field.field_type,
                    options=form_field.options,
                    is_sensitive=int(verdict.is_sensitive),
                )
            )

            value: Optional[str] = None

            if verdict.resolution is Resolution.ANSWER:
                value = verdict.answer
                source = verdict.source

            elif verdict.resolution is Resolution.GENERATE:
                value = self.questions.generate_prose(question_text, job)
                source = "generated"
                if value:
                    # Generated prose is a factual claim surface - audit it.
                    audit = audit_text(
                        value, self.candidate, job=job,
                        resume_text=(resume.extracted_text or "" if resume else ""),
                        claude=self.claude,
                    )
                    if not audit.passed:
                        log.error(
                            "Generated answer failed the truthfulness audit; asking you instead:\n%s",
                            audit.summary(),
                        )
                        value = None

            else:
                value = None
                source = "human"

            # --- escalate to the human --------------------------------
            if value is None:
                if not form_field.required and verdict.resolution is not Resolution.ASK_HUMAN:
                    # Optional field we could not fill - leave it blank rather
                    # than bothering the human.
                    continue
                answer = await self._ask_and_wait(
                    app, job, question_text, verdict.reason,
                    options=form_field.options, question_id=record.id,
                )
                if answer is None:
                    unresolved.append(question_text)
                    continue
                value = answer
                source = "human"

            result = await worker.fill_field(form_field, value)
            if result.ok:
                filled_values[question_text] = value
                self.db.answer_question(record.id, value, source, verdict.confidence)  # type: ignore[arg-type]
            else:
                log.warning("Could not fill '%s': %s", question_text, result.error)
                if form_field.required:
                    unresolved.append(question_text)

            await asyncio.sleep(0.2)  # keep interaction at human pace

        return unresolved

    # ------------------------------------------------------------------ #
    async def _handle_upload(
        self,
        worker: PlaywrightWorker,
        form_field: FormField,
        resume: Optional[Resume],
        cover_letter: Optional[CoverLetter],
        filled_values: Dict[str, str],
    ) -> None:
        """Attach the resume or cover letter to a file input."""
        if form_field.wants_cover_letter() and cover_letter is not None:
            path = cover_letter.pdf_path or cover_letter.file_path
            if path:
                result = await worker.upload_file(form_field, Path(path))
                if result.ok:
                    filled_values[form_field.question_text] = Path(path).name
            return

        if resume is None:
            log.warning("A resume upload was requested but no resume is selected")
            return
        result = await worker.upload_file(form_field, Path(resume.file_path))
        if result.ok:
            filled_values[form_field.question_text] = Path(resume.file_path).name

    # ------------------------------------------------------------------ #
    async def _ask_and_wait(
        self,
        app: Application,
        job: Job,
        question: str,
        reason: str,
        *,
        options: Optional[Sequence[str]] = None,
        question_id: Optional[int] = None,
    ) -> Optional[str]:
        """Ask the human over Telegram and block until they answer."""
        request = await self.state.ask_human(
            question,
            application_id=app.id,
            question_id=question_id,
            reason=reason,
            options=list(options or []),
        )

        score = self.db.get_score(job.id)  # type: ignore[arg-type]
        await self.notifier.send(
            NotificationType.HUMAN_INPUT_REQUIRED,
            notifications.human_input_required(
                request, job, score=score.match_score if score else None
            ),
            application_id=app.id, job_id=job.id,
        )

        self.db.transition_application(
            app.id,  # type: ignore[arg-type]
            AppState.WAITING_FOR_USER,
            note=f"Asked you: {question[:120]}",
        )

        answer = await self.state.wait_for_answer(
            request.request_uid, timeout_seconds=HUMAN_WAIT_SECONDS
        )

        if answer is None:
            log.info(
                "No answer yet for %s; leaving application #%s in WAITING_FOR_USER",
                request.request_uid, app.id,
            )
            return None

        # Answer arrived - go back to filling.
        self.db.transition_application(
            app.id,  # type: ignore[arg-type]
            AppState.APPLYING,
            note=f"Resumed with your answer to {request.request_uid}",
        )
        return answer

    # ------------------------------------------------------------------ #
    async def _review(
        self,
        app: Application,
        job: Job,
        resume: Optional[Resume],
        cover_letter: Optional[CoverLetter],
        *,
        unresolved: Sequence[str],
        validation_errors: Sequence[str],
        cover_letter_required: bool,
        filled_values: Dict[str, str],
        fields_snapshot: Sequence[FormField],
    ) -> GateResult:
        """Run the pre-submission audit and the autonomous gate."""
        # Identity fields must match the profile exactly.
        value_audit = audit_form_values(filled_values, self.candidate, job=job)

        # Any required field still empty after filling.
        empty_required = [
            f.question_text for f in fields_snapshot
            if f.required and not f.current_value and not f.is_file_upload
            and f.question_text not in filled_values
        ]

        score = self.db.get_score(job.id)  # type: ignore[arg-type]
        gate = evaluate_submission_gate(
            settings=self.settings,
            job=job,
            application=app,
            score=score,
            resume=resume,
            cover_letter_ok=cover_letter is not None,
            cover_letter_required=cover_letter_required,
            unanswered_required_fields=empty_required,
            unresolved_questions=list(unresolved),
            truthfulness_passed=value_audit.passed,
            truthfulness_findings=[str(f) for f in value_audit.blocking],
            work_authorization_known=self.candidate.work_authorization_known,
            captcha_seen=False,   # a CAPTCHA would have raised before we got here
            validation_errors=list(validation_errors),
            already_submitted=app.status == AppState.SUBMITTED.value,
            submitted_today=self.db.applications_submitted_today(),
            contradictions=[str(f) for f in value_audit.warnings],
        )

        self.db.record_event(
            "APPLICATION_REVIEWED",
            f"gate {'PASS' if gate.allowed else 'BLOCKED'}",
            application_id=app.id, job_id=job.id,
            metadata={"failed": gate.failed},
        )
        log_event(
            "READY_FOR_APPROVAL", job.summary(),
            application_id=app.id, job_id=job.id, blocked_by=gate.failed[:3],
        )
        return gate

    # ------------------------------------------------------------------ #
    async def _seek_approval(
        self,
        app: Application,
        job: Job,
        resume: Optional[Resume],
        gate: GateResult,
        cover_letter_required: bool,
    ) -> Optional[ApprovalDecision]:
        """Ask for approval, or take the autonomous path if it is unlocked."""
        autonomous, explanation = may_submit_now(self.settings, gate)
        if autonomous:
            log.info("Autonomous submission unlocked for #%s: %s", app.id, explanation)
            return ApprovalDecision.APPROVE

        await self.state.request_approval(app.id)  # type: ignore[arg-type]
        await self.notifier.send(
            NotificationType.APPLICATION_READY,
            notifications.application_ready(
                job, app, resume_name=resume.name if resume else "none",
                checks=gate.checklist(), concerns=gate.failed,
                cover_letter_generated=cover_letter_required,
            ),
            buttons=notifications.approval_buttons(app.id),  # type: ignore[arg-type]
            application_id=app.id, job_id=job.id,
        )

        return await self.state.wait_for_approval(
            app.id, timeout_seconds=HUMAN_WAIT_SECONDS  # type: ignore[arg-type]
        )

    # ------------------------------------------------------------------ #
    async def _submit(
        self, worker: PlaywrightWorker, app: Application, job: Job, gate: GateResult
    ) -> ApplicationOutcome:
        """Click submit and verify. Never called without approval."""
        application_id = app.id
        assert application_id is not None

        if self.settings.test_mode:
            # Belt and braces: even an approved application does not submit in
            # test mode.
            self.db.transition_application(
                application_id, AppState.READY_FOR_APPROVAL, force=True,
                note="TEST_MODE - filled but not submitted",
            )
            return ApplicationOutcome(
                application_id, AppState.READY_FOR_APPROVAL, gate=gate,
                reason="TEST_MODE - form was filled but not submitted",
            )

        self.db.transition_application(application_id, AppState.SUBMITTING)
        result: SubmissionResult = await worker.click_submit(screenshot_dir=SCREENSHOT_DIR)

        if result.page_kind is PageKind.CONFIRMATION:
            app = self.db.transition_application(application_id, AppState.SUBMITTED)
            self.db.update_application(
                application_id,
                confirmation_id=result.confirmation_id,
                confirmation_text=result.confirmation_text[:1000],
            )
            self.db.set_job_status(job.id, "APPLIED")  # type: ignore[arg-type]
            log_event("APPLICATION_SUBMITTED", job.summary(),
                      application_id=application_id, job_id=job.id,
                      confirmation=result.confirmation_id)
            await self.notifier.send(
                NotificationType.APPLICATION_SUBMITTED,
                notifications.application_submitted(
                    job, app, confirmation_id=result.confirmation_id
                ),
                application_id=application_id, job_id=job.id,
            )
            return ApplicationOutcome(
                application_id, AppState.SUBMITTED, submitted=True,
                confirmation_id=result.confirmation_id, gate=gate,
                reason="Submission confirmed by the site",
            )

        # We clicked but the page did not confirm. Never retry a submit blindly.
        reason = "; ".join(result.signals[:4]) or f"page is {result.page_kind.value}"
        self.db.transition_application(
            application_id, AppState.NEEDS_HUMAN_REVIEW, force=True,
            note=f"Clicked submit but saw no confirmation: {reason}",
        )
        log_event("SUBMISSION_UNCONFIRMED", reason,
                  application_id=application_id, job_id=job.id)
        await self.notifier.send(
            NotificationType.APPLICATION_FAILED,
            notifications.application_needs_review(job, application_id, reason),
            application_id=application_id, job_id=job.id,
        )
        return ApplicationOutcome(
            application_id, AppState.NEEDS_HUMAN_REVIEW, gate=gate,
            reason=f"Submission unconfirmed: {reason}",
        )

    # ================================================================== #
    # Blocked paths
    # ================================================================== #
    async def _park_captcha(
        self, application_id: int, job: Job, message: str
    ) -> ApplicationOutcome:
        """A CAPTCHA appeared. Stop, notify, do not attempt to solve it."""
        self.db.transition_application(
            application_id, AppState.CAPTCHA_REQUIRED, force=True, note=message[:400]
        )
        log_event("CAPTCHA_REQUIRED", message[:200], application_id=application_id, job_id=job.id)
        await self.notifier.send(
            NotificationType.CAPTCHA_REQUIRED,
            notifications.captcha_required(job, application_id, job.best_url),
            application_id=application_id, job_id=job.id,
        )
        return ApplicationOutcome(
            application_id, AppState.CAPTCHA_REQUIRED, reason="CAPTCHA detected"
        )

    async def _park_auth(
        self, application_id: int, job: Job, message: str
    ) -> ApplicationOutcome:
        """The site needs an interactive login only the human can perform."""
        self.db.transition_application(
            application_id, AppState.FAILED, force=True, error=message[:400],
            note="Needs an interactive login",
        )
        log_event("AUTH_REQUIRED", message[:200], application_id=application_id, job_id=job.id)
        await self.notifier.send(
            NotificationType.SESSION_EXPIRED,
            notifications.session_expired(job.source or "this site"),
            application_id=application_id, job_id=job.id,
        )
        return ApplicationOutcome(
            application_id, AppState.FAILED, reason="Interactive login required"
        )
