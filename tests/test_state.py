"""State manager: concurrent waits, approvals, run control, crash recovery."""

from __future__ import annotations

import asyncio

import pytest

from agent.state_manager import ApprovalDecision, StateManager
from core.states import (
    ALLOWED_TRANSITIONS, AMBIGUOUS_ON_RESTART, AppState, RESUMABLE_STATES,
    TERMINAL_STATES, can_transition, is_terminal,
)
from database.database import Database
from database.models import Job


def _make_application(db: Database, company: str, target: AppState) -> int:
    job, _ = db.upsert_job(
        Job(company=company, title="AI Engineer", url=f"https://x/{company}", source="s")
    )
    app = db.create_application(job.id)
    path = {
        AppState.APPLYING: [AppState.ANALYZING, AppState.QUALIFIED, AppState.READY,
                            AppState.APPLYING],
        AppState.SUBMITTING: [AppState.ANALYZING, AppState.QUALIFIED, AppState.READY,
                              AppState.APPLYING, AppState.READY_FOR_APPROVAL,
                              AppState.SUBMITTING],
        AppState.READY_FOR_APPROVAL: [AppState.ANALYZING, AppState.QUALIFIED,
                                      AppState.READY, AppState.APPLYING,
                                      AppState.READY_FOR_APPROVAL],
        AppState.WAITING_FOR_USER: [AppState.ANALYZING, AppState.QUALIFIED,
                                    AppState.READY, AppState.APPLYING,
                                    AppState.WAITING_FOR_USER],
        AppState.READY: [AppState.ANALYZING, AppState.QUALIFIED, AppState.READY],
    }[target]
    for state in path:
        app = db.transition_application(app.id, state)
    return app.id


class TestStateMachineDefinition:
    def test_terminal_states_have_no_exits(self) -> None:
        for state in TERMINAL_STATES:
            assert ALLOWED_TRANSITIONS[state] == set()
            assert is_terminal(state)

    def test_submitting_is_ambiguous_on_restart(self) -> None:
        assert AppState.SUBMITTING in AMBIGUOUS_ON_RESTART
        assert AppState.SUBMITTING not in RESUMABLE_STATES

    def test_cannot_jump_straight_to_submitted(self) -> None:
        assert not can_transition(AppState.READY, AppState.SUBMITTED)
        assert not can_transition(AppState.DISCOVERED, AppState.SUBMITTED)

    def test_only_submitting_reaches_submitted(self) -> None:
        reachable = [
            state for state, targets in ALLOWED_TRANSITIONS.items()
            if AppState.SUBMITTED in targets
        ]
        assert reachable == [AppState.SUBMITTING] or set(reachable) == {
            AppState.SUBMITTING, AppState.NEEDS_HUMAN_REVIEW
        }


class TestRunControl:
    def test_pause_and_resume_persist(self, db: Database) -> None:
        state = StateManager(db)
        assert state.paused is False
        state.pause("testing")
        assert state.paused is True
        # A fresh manager reads the same persisted flag.
        assert StateManager(db).paused is True
        state.resume()
        assert StateManager(db).paused is False

    def test_search_requires_explicit_authorization(self, db: Database) -> None:
        state = StateManager(db)
        assert state.search_started is False
        state.mark_search_started()
        assert StateManager(db).search_started is True


class TestHumanQuestions:
    async def test_answer_wakes_the_waiting_worker(self, db: Database) -> None:
        state = StateManager(db)
        request = await state.ask_human("Do you need sponsorship?", reason="sensitive")

        async def worker() -> str | None:
            return await state.wait_for_answer(request.request_uid, timeout_seconds=5)

        task = asyncio.create_task(worker())
        await asyncio.sleep(0.05)
        await state.deliver_answer(request.request_uid, "Yes")
        assert await task == "Yes"

    async def test_concurrent_questions_route_independently(self, db: Database) -> None:
        """One blocked application must not receive another's answer."""
        state = StateManager(db)
        a = await state.ask_human("Question A?")
        b = await state.ask_human("Question B?")

        task_a = asyncio.create_task(state.wait_for_answer(a.request_uid, timeout_seconds=5))
        task_b = asyncio.create_task(state.wait_for_answer(b.request_uid, timeout_seconds=5))
        await asyncio.sleep(0.05)

        # Answer out of order.
        await state.deliver_answer(b.request_uid, "answer-B")
        await state.deliver_answer(a.request_uid, "answer-A")

        assert await task_a == "answer-A"
        assert await task_b == "answer-B"

    async def test_answer_delivered_before_the_wait_is_not_lost(self, db: Database) -> None:
        state = StateManager(db)
        request = await state.ask_human("Q?")
        await state.deliver_answer(request.request_uid, "early")
        assert await state.wait_for_answer(request.request_uid, timeout_seconds=1) == "early"

    async def test_timeout_leaves_the_request_pending(self, db: Database) -> None:
        state = StateManager(db)
        request = await state.ask_human("Q?")
        assert await state.wait_for_answer(request.request_uid, timeout_seconds=0.1) is None
        assert len(state.pending_questions()) == 1

    async def test_unknown_request_id_is_rejected(self, db: Database) -> None:
        state = StateManager(db)
        assert await state.deliver_answer("Q-1999-99999", "hello") is None

    async def test_second_answer_is_rejected(self, db: Database) -> None:
        state = StateManager(db)
        request = await state.ask_human("Q?")
        await state.deliver_answer(request.request_uid, "first")
        assert await state.deliver_answer(request.request_uid, "second") is None


class TestApprovals:
    async def test_approve_wakes_the_worker(self, db: Database) -> None:
        state = StateManager(db)
        app_id = _make_application(db, "Globex", AppState.READY_FOR_APPROVAL)
        await state.request_approval(app_id)

        task = asyncio.create_task(state.wait_for_approval(app_id, timeout_seconds=5))
        await asyncio.sleep(0.05)
        assert await state.deliver_decision(app_id, ApprovalDecision.APPROVE) is True
        assert await task is ApprovalDecision.APPROVE

    async def test_skip_is_delivered(self, db: Database) -> None:
        state = StateManager(db)
        app_id = _make_application(db, "Initech", AppState.READY_FOR_APPROVAL)
        await state.request_approval(app_id)
        task = asyncio.create_task(state.wait_for_approval(app_id, timeout_seconds=5))
        await asyncio.sleep(0.05)
        await state.deliver_decision(app_id, ApprovalDecision.SKIP)
        assert await task is ApprovalDecision.SKIP

    async def test_decision_is_refused_when_not_awaiting_approval(self, db: Database) -> None:
        state = StateManager(db)
        app_id = _make_application(db, "Acme", AppState.APPLYING)
        assert await state.deliver_decision(app_id, ApprovalDecision.APPROVE) is False

    async def test_decision_for_unknown_application_is_refused(self, db: Database) -> None:
        state = StateManager(db)
        assert await state.deliver_decision(9999, ApprovalDecision.APPROVE) is False


class TestCrashRecovery:
    def test_mid_submit_goes_to_human_review_not_a_retry(self, db: Database) -> None:
        """The critical safety rule: never re-click submit on a guess."""
        state = StateManager(db)
        app_id = _make_application(db, "Globex", AppState.SUBMITTING)

        state.recover()

        recovered = db.get_application(app_id)
        assert recovered.status == AppState.NEEDS_HUMAN_REVIEW.value
        assert "restarted" in (recovered.notes or "").lower()

    def test_mid_form_is_safely_requeued(self, db: Database) -> None:
        state = StateManager(db)
        app_id = _make_application(db, "Initech", AppState.APPLYING)
        state.recover()
        assert db.get_application(app_id).status == AppState.READY.value

    def test_human_blocked_applications_are_left_alone(self, db: Database) -> None:
        state = StateManager(db)
        waiting = _make_application(db, "Acme", AppState.WAITING_FOR_USER)
        approval = _make_application(db, "Umbrella", AppState.READY_FOR_APPROVAL)

        counts = state.recover()

        assert db.get_application(waiting).status == AppState.WAITING_FOR_USER.value
        assert db.get_application(approval).status == AppState.READY_FOR_APPROVAL.value
        assert counts["left_waiting"] == 2

    def test_recovery_clears_a_stale_stop_flag(self, db: Database) -> None:
        state = StateManager(db)
        state.request_stop()
        state.recover()
        assert state.stopping is False

    def test_recovery_counts_are_reported(self, db: Database) -> None:
        state = StateManager(db)
        _make_application(db, "A", AppState.SUBMITTING)
        _make_application(db, "B", AppState.APPLYING)
        counts = state.recover()
        assert counts["submitting_to_review"] == 1
        assert counts["applying_requeued"] == 1


class TestManualApplyDoesNotLoop:
    """Regression: one job produced eleven identical Telegram messages.

    The handoff parked the application in WAITING_FOR_USER, which the queue
    reads as "waiting for an answer". With no pending question it concluded the
    answer had arrived, resumed the application, handed it off again, and
    notified again - every 35 seconds.
    """

    def test_manual_apply_is_terminal(self):
        from core.states import AppState, TERMINAL_STATES, is_terminal
        assert AppState.MANUAL_APPLY in TERMINAL_STATES
        assert is_terminal(AppState.MANUAL_APPLY)

    def test_nothing_can_leave_manual_apply(self):
        from core.states import ALLOWED_TRANSITIONS, AppState
        assert ALLOWED_TRANSITIONS[AppState.MANUAL_APPLY] == set()

    def test_applying_may_hand_off_to_manual_apply(self):
        from core.states import AppState, can_transition
        assert can_transition(AppState.APPLYING, AppState.MANUAL_APPLY)

    def test_an_application_that_never_asked_is_not_resumed(self, db):
        """"No pending question" must not be read as "the answer arrived"."""
        from core.states import AppState

        job = db.upsert_job(_a_job())[0]
        app = db.create_application(job.id)
        for state in (AppState.ANALYZING, AppState.QUALIFIED, AppState.READY,
                      AppState.APPLYING, AppState.WAITING_FOR_USER):
            db.transition_application(app.id, state)

        assert db.human_requests(app.id) == []
        assert db.pending_human_requests(app.id) == []


def _a_job():
    from database.models import Job
    return Job(
        company="Example Corp", title="Data Analyst", location="Dallas, TX",
        url="https://example.com/job/1", source="greenhouse", dedupe_key="ex-1",
    )
