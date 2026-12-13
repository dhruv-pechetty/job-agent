"""End-to-end: a real browser filling a real form, with the human in the loop.

These drive Chromium against the local fixture at
``tests/fixtures/mock_application.html``. They are the tests that would catch a
regression in the parts that actually touch an employer's site.

Marked ``browser``; skip them with ``-m 'not browser'``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from agent.application_agent import ApplicationAgent
from agent.state_manager import ApprovalDecision, StateManager
from browser.browser_manager import BrowserManager
from browser.playwright_worker import PlaywrightWorker
from core.states import AppState
from database.database import Database
from database.models import Job, Resume
from telegram.notifications import Notifier

pytestmark = pytest.mark.browser

FIXTURE = Path(__file__).parent / "fixtures" / "mock_application.html"
FIXTURE_URL = f"file://{FIXTURE.resolve()}"


class FakeTelegram:
    def __init__(self) -> None:
        self.chat_id = "12345"
        self.token = "fake"
        self.sent: list[dict] = []

    @property
    def configured(self) -> bool:
        return True

    async def send(self, text: str, **kwargs):
        self.sent.append({"text": text, **kwargs})
        return {"message_id": len(self.sent)}

    async def close(self) -> None:
        return None

    def texts_containing(self, needle: str) -> list[str]:
        return [m["text"] for m in self.sent if needle in m["text"]]


async def _play_human(db: Database, state: StateManager, *, ticks: int = 600) -> None:
    """Stand in for the person on the other end of Telegram.

    Answers every question the agent asks and approves anything that reaches
    READY_FOR_APPROVAL, so the flow runs to completion instead of blocking on
    the 15-minute human wait.
    """
    answered: set[str] = set()
    decided: set[int] = set()
    for _ in range(ticks):
        for request in state.pending_questions():
            if request.request_uid in answered:
                continue
            options = request.option_list
            await state.deliver_answer(
                request.request_uid, options[0] if options else "Yes"
            )
            answered.add(request.request_uid)

        for app in db.list_applications(AppState.READY_FOR_APPROVAL, limit=20):
            if app.id in decided:
                continue
            if await state.deliver_decision(app.id, ApprovalDecision.APPROVE):
                decided.add(app.id)

        await asyncio.sleep(0.05)


@pytest.fixture
async def browser():
    manager = BrowserManager(headless=True)
    await manager.start()
    yield manager
    await manager.stop()


class TestFormDiscoveryAndFilling:
    async def test_discovers_every_field_with_usable_labels(self, browser) -> None:
        async with browser.page() as page:
            worker = PlaywrightWorker(page)
            await worker.navigate(FIXTURE_URL)
            fields = await worker.discover()

        labels = {f.question_text for f in fields}
        assert "First Name" in labels
        assert "Email" in labels
        assert "Resume/CV" in labels
        # The radio group must take the fieldset legend, not the "Yes" option label.
        assert any("authorized to work" in label.lower() for label in labels)

    async def test_fills_and_verifies_every_field_type(self, browser) -> None:
        async with browser.page() as page:
            worker = PlaywrightWorker(page)
            await worker.navigate(FIXTURE_URL)
            fields = {f.element_id: f for f in await worker.discover()}

            text = await worker.fill_field(fields["first_name"], "Jordan")
            select = await worker.fill_field(fields["degree_sel"], "Master's Degree")
            checkbox = await worker.fill_field(fields["terms"], "yes")

            radio_field = next(f for f in fields.values() if f.field_type == "radio")
            radio = await worker.fill_field(radio_field, "Yes")

        assert text.ok and text.verified
        assert select.ok and select.verified
        assert checkbox.ok and checkbox.verified
        assert radio.ok and radio.verified

    async def test_uploads_a_file(self, browser, tmp_path: Path) -> None:
        resume = tmp_path / "resume.pdf"
        resume.write_bytes(b"%PDF-1.4 test")

        async with browser.page() as page:
            worker = PlaywrightWorker(page)
            await worker.navigate(FIXTURE_URL)
            field = next(f for f in await worker.discover() if f.wants_resume())
            result = await worker.upload_file(field, resume)

        assert result.ok

    async def test_missing_upload_file_is_reported_not_raised(self, browser) -> None:
        async with browser.page() as page:
            worker = PlaywrightWorker(page)
            await worker.navigate(FIXTURE_URL)
            field = next(f for f in await worker.discover() if f.wants_resume())
            result = await worker.upload_file(field, Path("/nonexistent/nope.pdf"))

        assert not result.ok
        assert "does not exist" in result.error


class TestSubmission:
    async def test_submit_button_is_distinguished_from_a_wizard_next(self, browser) -> None:
        async with browser.page() as page:
            worker = PlaywrightWorker(page)
            await worker.navigate(FIXTURE_URL)
            button = await worker.find_submit_button()
            text = (await button.inner_text()).strip().lower()

        assert "submit" in text
        assert "continue" not in text

    async def test_unfilled_required_fields_yield_no_confirmation(self, browser) -> None:
        """Clicking submit is not evidence: the form blocks and we must say so."""
        async with browser.page() as page:
            worker = PlaywrightWorker(page)
            await worker.navigate(FIXTURE_URL)
            result = await worker.click_submit()

        assert result.submitted is True          # we did click
        assert result.confirmation_id is None    # but nothing confirmed it
        assert result.is_ambiguous is True       # so a human decides

    async def test_confirmation_is_detected_and_the_id_extracted(
        self, browser, tmp_path: Path
    ) -> None:
        resume = tmp_path / "resume.pdf"
        resume.write_bytes(b"%PDF-1.4 test")

        async with browser.page() as page:
            worker = PlaywrightWorker(page)
            await worker.navigate(FIXTURE_URL)
            fields = {f.element_id: f for f in await worker.discover()}

            # The fixture marks these required, so the form will not submit
            # until they are filled - same as a real application.
            await worker.fill_field(fields["first_name"], "Jordan")
            await worker.fill_field(fields["last_name"], "Rivera")
            await worker.fill_field(fields["email"], "jordan.rivera@example.edu")
            await worker.upload_file(fields["resume"], resume)

            result = await worker.click_submit()

        assert result.submitted
        assert result.confirmation_id == "GLX-2026-44190"
        assert not result.is_ambiguous


class TestFullApplicationFlow:
    """The whole loop: fill, ask the human, resume, approve, and stop at TEST_MODE."""

    async def _setup(self, db: Database, tmp_path: Path, settings):
        resume_file = tmp_path / "ai_ml_resume.pdf"
        resume_file.write_bytes(b"%PDF-1.4 test resume")
        db.upsert_resume(Resume(
            name="ai_ml_resume", file_path=str(resume_file), category="ai_ml",
            extracted_text="Python PyTorch LLM RAG machine learning",
            metadata='{"skills":["python","pytorch","llm","rag"],"titles":["AI Engineer"],'
                     '"category":"ai_ml","keywords":["python","pytorch"]}',
        ))
        job, _ = db.upsert_job(Job(
            company="Globex", title="AI Engineer Intern", location="Boston, MA",
            url=FIXTURE_URL, apply_url=FIXTURE_URL, source="greenhouse",
            description="Build LLM systems in Python.", is_active=1,
        ))
        from database.models import MatchBreakdown
        db.save_score(job.id, MatchBreakdown(total=91.0, dimensions={}, label="EXCELLENT"))

        app = db.create_application(job.id)
        for state in (AppState.ANALYZING, AppState.QUALIFIED, AppState.READY):
            app = db.transition_application(app.id, state)
        return job, app

    async def test_agent_pauses_on_a_sensitive_question_then_resumes(
        self, db: Database, tmp_path: Path, browser, candidate, settings
    ) -> None:
        job, app = await self._setup(db, tmp_path, settings)
        state = StateManager(db)
        telegram = FakeTelegram()
        agent = ApplicationAgent(
            db, candidate, state, browser, Notifier(telegram),  # type: ignore[arg-type]
            settings=settings, claude=None,
        )

        helper = asyncio.create_task(_play_human(db, state))
        try:
            outcome = await asyncio.wait_for(agent.apply(app.id), timeout=120)
        finally:
            helper.cancel()

        # The sponsorship question is sensitive and unanswered in the profile,
        # so the agent must have asked rather than guessed.
        asked = [r.question for r in db.pending_human_requests()] + [
            q.question for q in db.list_questions(app.id)
        ]
        assert any("sponsorship" in q.lower() for q in asked)
        assert telegram.texts_containing("APPLICATION NEEDS YOUR INPUT")

        # TEST_MODE means it prepared everything and stopped short of submitting.
        assert outcome.final_state is AppState.READY_FOR_APPROVAL
        assert outcome.submitted is False
        assert "TEST_MODE" in outcome.reason

    async def test_identity_fields_come_from_the_verified_profile(
        self, db: Database, tmp_path: Path, browser, candidate, settings
    ) -> None:
        job, app = await self._setup(db, tmp_path, settings)
        state = StateManager(db)
        agent = ApplicationAgent(
            db, candidate, state, browser, Notifier(FakeTelegram()),  # type: ignore[arg-type]
            settings=settings, claude=None,
        )

        helper = asyncio.create_task(_play_human(db, state))
        try:
            await asyncio.wait_for(agent.apply(app.id), timeout=120)
        finally:
            helper.cancel()

        filled = db.get_application(app.id).filled_fields
        assert filled.get("First Name") == "Jordan"
        assert filled.get("Last Name") == "Rivera"
        assert filled.get("Email") == "jordan.rivera@example.edu"
        assert filled.get("Expected graduation date") == "2027-05"

    async def test_a_submitted_application_is_never_reapplied_to(
        self, db: Database, tmp_path: Path, browser, candidate, settings
    ) -> None:
        job, app = await self._setup(db, tmp_path, settings)
        for state_name in (AppState.APPLYING, AppState.READY_FOR_APPROVAL,
                           AppState.SUBMITTING, AppState.SUBMITTED):
            db.transition_application(app.id, state_name)

        agent = ApplicationAgent(
            db, candidate, StateManager(db), browser,
            Notifier(FakeTelegram()),  # type: ignore[arg-type]
            settings=settings, claude=None,
        )
        outcome = await agent.apply(app.id)

        assert outcome.final_state is AppState.SUBMITTED
        assert "Already submitted" in outcome.reason
