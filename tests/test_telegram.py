"""Telegram: command parsing, handlers, notification templates, dispatch."""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

import pytest

from agent.state_manager import ApprovalDecision, StateManager
from core.states import AppState
from database.database import Database
from database.models import Application, HumanRequest, Job
from telegram import handlers, notifications
from telegram.bot import TelegramBot
from telegram.client import InlineButton, _split_message, keyboard
from telegram.notifications import Notifier


class FakeTelegram:
    """Records what would have been sent instead of hitting the network."""

    def __init__(self, chat_id: str = "12345") -> None:
        self.chat_id = chat_id
        self.token = "fake-token"
        self.sent: List[Dict[str, Any]] = []
        self.callbacks_answered: List[str] = []

    @property
    def configured(self) -> bool:
        return True

    async def send(self, text: str, *, buttons=None, parse_mode=None, silent=False, chat_id=None):
        self.sent.append({"text": text, "buttons": buttons, "silent": silent})
        return {"message_id": len(self.sent)}

    async def answer_callback(self, callback_id: str, text: str = "") -> None:
        self.callbacks_answered.append(text)

    async def health_check(self):
        return True, "@fake_bot"

    async def drop_pending_updates(self) -> None:
        return None

    async def close(self) -> None:
        return None

    @property
    def last(self) -> str:
        return self.sent[-1]["text"] if self.sent else ""


def _seed_job(db: Database, company: str = "Globex", score: float | None = 91.0) -> Job:
    job, _ = db.upsert_job(Job(
        company=company, title="AI Engineer Intern", location="Boston, MA",
        url=f"https://boards.greenhouse.io/{company}/jobs/1", source="greenhouse",
    ))
    if score is not None:
        from database.models import MatchBreakdown
        db.save_score(job.id, MatchBreakdown(total=score, dimensions={}, label="EXCELLENT"))
    return db.get_job(job.id)


def _context(db: Database, state: StateManager, args: List[str], raw: str = "") -> handlers.CommandContext:
    return handlers.CommandContext(
        db=db, state=state, args=args, raw_text=raw, chat_id="12345"
    )


class TestCommandParsing:
    @pytest.mark.parametrize(
        "text,command,args",
        [
            ("/status", "status", []),
            ("/approve 12", "approve", ["12"]),
            ("/answer Q-2026-00042 Yes", "answer", ["Q-2026-00042", "Yes"]),
            ("/answer@JobBot Q-1 Boston", "answer", ["Q-1", "Boston"]),
            ("/threshold 80", "threshold", ["80"]),
            ("not a command", None, []),
            ("", None, []),
        ],
    )
    def test_parses(self, text: str, command, args) -> None:
        assert handlers.parse_command(text) == (command, args)

    def test_quoted_arguments_stay_together(self) -> None:
        cmd, args = handlers.parse_command('/answer Q-1 "New York City"')
        assert args == ["Q-1", "New York City"]


class TestSyncHandlers:
    def test_status_reports_counts(self, db: Database) -> None:
        _seed_job(db)
        text, _ = handlers.handle_status(_context(db, StateManager(db), []))
        assert "AGENT STATUS" in text
        assert "Jobs found:" in text

    def test_start_shows_authorization_state(self, db: Database) -> None:
        state = StateManager(db)
        text, _ = handlers.handle_start(_context(db, state, []))
        assert "START JOB SEARCH" in text
        state.mark_search_started()
        text, _ = handlers.handle_start(_context(db, state, []))
        assert "Search authorised: YES" in text

    def test_pending_is_empty_when_nothing_waits(self, db: Database) -> None:
        text, _ = handlers.handle_pending(_context(db, StateManager(db), []))
        assert "Nothing is waiting on you" in text

    def test_pending_lists_open_questions(self, db: Database) -> None:
        db.create_human_request("Do you need sponsorship?")
        text, _ = handlers.handle_pending(_context(db, StateManager(db), []))
        assert "Q-" in text
        assert "/answer" in text

    def test_pause_and_resume(self, db: Database) -> None:
        state = StateManager(db)
        handlers.handle_pause(_context(db, state, []))
        assert state.paused is True
        handlers.handle_resume(_context(db, state, []))
        assert state.paused is False

    def test_threshold_rejects_non_numeric(self, db: Database) -> None:
        text, _ = handlers.handle_threshold(_context(db, StateManager(db), ["abc"]))
        assert "not a number" in text

    def test_threshold_rejects_out_of_range(self, db: Database) -> None:
        text, _ = handlers.handle_threshold(_context(db, StateManager(db), ["150"]))
        assert "between 0 and 100" in text

    def test_top_lists_scored_jobs(self, db: Database) -> None:
        _seed_job(db, score=91.0)
        text, _ = handlers.handle_top(_context(db, StateManager(db), []))
        assert "91" in text


class TestAsyncHandlers:
    async def test_answer_delivers_to_the_waiting_worker(self, db: Database) -> None:
        state = StateManager(db)
        request = await state.ask_human("Do you need sponsorship?", reason="sensitive")
        text, _ = await handlers.handle_answer(
            _context(db, state, [request.request_uid, "Yes"])
        )
        assert "Recorded" in text
        assert db.get_human_request(request.request_uid).answer == "Yes"

    async def test_answer_to_unknown_id_is_reported(self, db: Database) -> None:
        text, _ = await handlers.handle_answer(
            _context(db, StateManager(db), ["Q-1999-00001", "Yes"])
        )
        assert "don't have a question" in text

    async def test_answer_validates_against_options(self, db: Database) -> None:
        """A vague answer must not be accepted for a constrained field."""
        state = StateManager(db)
        request = await state.ask_human(
            "Do you require sponsorship?", options=["Yes", "No"]
        )
        text, _ = await handlers.handle_answer(
            _context(db, state, [request.request_uid, "maybe", "later"])
        )
        assert "doesn't match" in text
        assert db.get_human_request(request.request_uid).status == "PENDING"

    async def test_answer_with_no_args_lists_open_questions(self, db: Database) -> None:
        state = StateManager(db)
        await state.ask_human("Question one?")
        text, _ = await handlers.handle_answer(_context(db, state, []))
        assert "Open questions" in text

    async def test_approve_refuses_in_test_mode(self, db: Database, monkeypatch) -> None:
        from core import config

        state = StateManager(db)
        job = _seed_job(db)
        app = db.create_application(job.id)
        for s in (AppState.ANALYZING, AppState.QUALIFIED, AppState.READY,
                  AppState.APPLYING, AppState.READY_FOR_APPROVAL):
            app = db.transition_application(app.id, s)

        text, _ = await handlers.handle_approve(_context(db, state, [str(app.id)]))
        assert "TEST_MODE" in text

    async def test_reject_marks_the_application(self, db: Database) -> None:
        state = StateManager(db)
        job = _seed_job(db)
        app = db.create_application(job.id)
        text, _ = await handlers.handle_reject(_context(db, state, [str(app.id)]))
        assert "REJECTED" in text
        assert db.get_application(app.id).status == AppState.REJECTED.value


class TestNotificationTemplates:
    def test_human_input_message_carries_everything_needed(self) -> None:
        job = Job(company="Globex", title="AI Engineer Intern", location="Boston")
        request = HumanRequest(
            request_uid="Q-2026-00042", application_id=12,
            question="Will you require sponsorship?",
            reason="Sensitive category with no verified answer.",
            suggested_options='["Yes","No"]',
        )
        text = notifications.human_input_required(request, job, score=91.0)
        for expected in ("APPLICATION NEEDS YOUR INPUT", "Globex", "AI Engineer Intern",
                         "Q-2026-00042", "/answer Q-2026-00042", "Yes / No", "91%"):
            assert expected in text

    def test_approval_message_shows_the_checklist(self) -> None:
        job = Job(company="Globex", title="AI Engineer Intern", match_score=91.0)
        app = Application(id=12, job_id=1)
        text = notifications.application_ready(
            job, app, resume_name="ai_ml_resume",
            checks=[("Resume verified", True), ("Cover letter verified", False)],
            concerns=["Posting mentions 2+ years"],
        )
        assert "✓ Resume verified" in text
        assert "✗ Cover letter verified" in text
        assert "Potential concerns:" in text

    def test_captcha_message_says_it_will_not_bypass(self) -> None:
        job = Job(company="Globex", title="AI Engineer Intern")
        text = notifications.captcha_required(job, 12, "https://x/apply")
        assert "will not attempt to bypass" in text
        assert "/resume_app 12" in text

    def test_unconfirmed_submission_refuses_to_retry(self) -> None:
        job = Job(company="Globex", title="AI Engineer Intern")
        text = notifications.application_needs_review(job, 12, "no confirmation text")
        assert "will NOT retry" in text
        assert "/submitted 12" in text

    def test_approval_buttons_are_well_formed(self) -> None:
        rows = notifications.approval_buttons(12)
        payload = keyboard(rows)
        data = [b["callback_data"] for row in payload["inline_keyboard"] for b in row]
        assert "approve:12" in data
        assert "skip:12" in data
        assert "review:12" in data

    def test_daily_summary_includes_every_metric(self) -> None:
        text = notifications.daily_summary({
            "date": "2026-09-05", "discovered": 143, "analyzed": 119, "qualified": 31,
            "prepared": 17, "submitted": 12, "waiting": 2, "skipped": 88,
            "top_match": "94% - AI Engineer - Company A", "errors": 0,
        })
        for expected in ("143", "119", "31", "17", "12", "88", "94%"):
            assert expected in text


class TestNotifier:
    async def test_sends_and_records(self, db: Database) -> None:
        fake = FakeTelegram()
        notifier = Notifier(fake)  # type: ignore[arg-type]
        await notifier.send("APPLICATION_READY", "hello")
        assert fake.sent[0]["text"] == "hello"

    async def test_send_failure_does_not_raise(self, db: Database) -> None:
        class Broken(FakeTelegram):
            async def send(self, *a, **k):
                raise RuntimeError("network down")

        notifier = Notifier(Broken())  # type: ignore[arg-type]
        assert await notifier.send("AGENT_ERROR", "hello") is None


class TestMessageSplitting:
    def test_long_messages_are_split_under_the_cap(self) -> None:
        text = "\n".join(f"line {i} " + "x" * 80 for i in range(300))
        chunks = _split_message(text)
        assert len(chunks) > 1
        assert all(len(c) <= 4096 for c in chunks)

    def test_short_messages_are_not_split(self) -> None:
        assert _split_message("hello") == ["hello"]


class TestBotDispatch:
    def _bot(self, db: Database) -> tuple[TelegramBot, FakeTelegram, StateManager]:
        fake = FakeTelegram()
        state = StateManager(db)
        return TelegramBot(fake, db, state), fake, state  # type: ignore[arg-type]

    async def test_messages_from_other_chats_are_ignored(self, db: Database) -> None:
        bot, fake, _ = self._bot(db)
        await bot.dispatch({"message": {"chat": {"id": "99999"}, "text": "/status"}})
        assert fake.sent == []

    async def test_start_phrase_authorizes_discovery(self, db: Database) -> None:
        bot, fake, state = self._bot(db)
        await bot.dispatch({"message": {"chat": {"id": "12345"}, "text": "START JOB SEARCH"}})
        assert state.search_started is True
        assert "authorised" in fake.last

    async def test_slash_command_is_dispatched(self, db: Database) -> None:
        bot, fake, _ = self._bot(db)
        await bot.dispatch({"message": {"chat": {"id": "12345"}, "text": "/status"}})
        assert "AGENT STATUS" in fake.last

    async def test_unknown_command_is_reported(self, db: Database) -> None:
        bot, fake, _ = self._bot(db)
        await bot.dispatch({"message": {"chat": {"id": "12345"}, "text": "/nonsense"}})
        assert "Unknown command" in fake.last

    async def test_bare_reply_routes_via_the_question_id_in_the_quoted_message(
        self, db: Database
    ) -> None:
        bot, fake, state = self._bot(db)
        request = await state.ask_human("Do you need sponsorship?")
        await bot.dispatch({"message": {
            "chat": {"id": "12345"}, "text": "Yes",
            "reply_to_message": {"text": f"Question:\nQUESTION_ID: {request.request_uid}"},
        }})
        assert db.get_human_request(request.request_uid).answer == "Yes"

    async def test_bare_reply_with_one_open_question_answers_it(self, db: Database) -> None:
        bot, fake, state = self._bot(db)
        request = await state.ask_human("Preferred office?")
        await bot.dispatch({"message": {"chat": {"id": "12345"}, "text": "Boston"}})
        assert db.get_human_request(request.request_uid).answer == "Boston"

    async def test_bare_reply_with_several_open_questions_asks_which(
        self, db: Database
    ) -> None:
        """A vague reply must never be applied to the wrong question."""
        bot, fake, state = self._bot(db)
        await state.ask_human("Question A?")
        await state.ask_human("Question B?")
        await bot.dispatch({"message": {"chat": {"id": "12345"}, "text": "Yes"}})
        assert "more than one question open" in fake.last
        assert len(state.pending_questions()) == 2

    async def test_approve_button_is_refused_in_test_mode(self, db: Database) -> None:
        bot, fake, state = self._bot(db)
        job = _seed_job(db)
        app = db.create_application(job.id)
        for s in (AppState.ANALYZING, AppState.QUALIFIED, AppState.READY,
                  AppState.APPLYING, AppState.READY_FOR_APPROVAL):
            app = db.transition_application(app.id, s)

        await bot.dispatch({"callback_query": {
            "id": "cb1", "data": f"approve:{app.id}",
            "message": {"chat": {"id": "12345"}},
        }})
        assert "TEST_MODE" in fake.last
        assert db.get_application(app.id).status == AppState.READY_FOR_APPROVAL.value

    async def test_callbacks_from_other_chats_are_refused(self, db: Database) -> None:
        bot, fake, _ = self._bot(db)
        await bot.dispatch({"callback_query": {
            "id": "cb1", "data": "approve:1", "message": {"chat": {"id": "666"}},
        }})
        assert fake.callbacks_answered == ["Not authorized"]

    async def test_malformed_callback_data_is_handled(self, db: Database) -> None:
        bot, fake, _ = self._bot(db)
        await bot.dispatch({"callback_query": {
            "id": "cb1", "data": "approve:notanumber",
            "message": {"chat": {"id": "12345"}},
        }})
        assert fake.callbacks_answered == ["Malformed request"]
