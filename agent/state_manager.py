"""Runtime coordination between the workers and the human.

Holds three things:

* **Run control** - paused / stopped flags, persisted so they survive a restart.
* **Human requests** - a worker blocks on :meth:`ask_human`; the Telegram
  handler calls :meth:`deliver_answer` and the worker wakes up. Multiple
  applications can wait on different questions at the same time.
* **Approvals** - the same pattern for the final APPROVE / SKIP decision.

The database is the source of truth; the in-process ``asyncio.Event`` objects
are only a fast path. After a crash, pending requests are still in
``human_requests`` and the answers arrive through the same command.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional

from core.logging_setup import get_logger, log_event
from core.states import (
    AMBIGUOUS_ON_RESTART,
    AppState,
    HUMAN_BLOCKED_STATES,
    HumanRequestStatus,
)
from database.database import Database
from database.models import HumanRequest

log = get_logger(__name__)

#: Key names in the ``agent_state`` table.
KEY_PAUSED = "paused"
KEY_STOPPING = "stopping"
KEY_STARTED = "search_started"


class ApprovalDecision(str, Enum):
    APPROVE = "APPROVE"
    SKIP = "SKIP"
    REVIEW = "REVIEW"


@dataclass
class PendingAnswer:
    """An in-flight question to the human."""

    request_uid: str
    application_id: Optional[int]
    event: asyncio.Event = field(default_factory=asyncio.Event)
    answer: Optional[str] = None


@dataclass
class PendingApproval:
    """An in-flight approval request."""

    application_id: int
    event: asyncio.Event = field(default_factory=asyncio.Event)
    decision: Optional[ApprovalDecision] = None


class StateManager:
    """Coordinates run control and human-in-the-loop waits."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._answers: Dict[str, PendingAnswer] = {}
        self._approvals: Dict[int, PendingApproval] = {}
        self._lock = asyncio.Lock()

    # ================================================================== #
    # Run control
    # ================================================================== #
    @property
    def paused(self) -> bool:
        return bool(self.db.get_state(KEY_PAUSED, False))

    @property
    def stopping(self) -> bool:
        return bool(self.db.get_state(KEY_STOPPING, False))

    @property
    def search_started(self) -> bool:
        """The agent does nothing until the human says START JOB SEARCH."""
        return bool(self.db.get_state(KEY_STARTED, False))

    def pause(self, reason: str = "") -> None:
        self.db.set_state(KEY_PAUSED, True)
        log_event("AGENT_PAUSED", reason)
        log.info("Agent paused. %s", reason)

    def resume(self) -> None:
        self.db.set_state(KEY_PAUSED, False)
        log_event("AGENT_RESUMED")
        log.info("Agent resumed")

    def request_stop(self) -> None:
        self.db.set_state(KEY_STOPPING, True)
        log_event("AGENT_STOPPING")
        log.info("Stop requested - workers will finish their current step and exit")

    def clear_stop(self) -> None:
        self.db.set_state(KEY_STOPPING, False)

    def mark_search_started(self) -> None:
        self.db.set_state(KEY_STARTED, True)
        log_event("SEARCH_AUTHORIZED", "Human issued START JOB SEARCH")

    # ================================================================== #
    # Human questions
    # ================================================================== #
    async def ask_human(
        self,
        question: str,
        *,
        application_id: Optional[int] = None,
        question_id: Optional[int] = None,
        reason: str = "",
        options: Optional[List[str]] = None,
        timeout_hours: int = 72,
    ) -> HumanRequest:
        """Create a pending question. Does not block - see :meth:`wait_for_answer`."""
        request = self.db.create_human_request(
            question,
            application_id=application_id,
            question_id=question_id,
            reason=reason,
            options=options,
            expires_in_hours=timeout_hours,
        )
        async with self._lock:
            self._answers[request.request_uid] = PendingAnswer(
                request_uid=request.request_uid, application_id=application_id
            )
        log_event(
            "HUMAN_INPUT_REQUIRED", question[:200],
            application_id=application_id, question_id=request.request_uid,
        )
        log.info("Asked human %s: %s", request.request_uid, question[:120])
        return request

    async def wait_for_answer(
        self, request_uid: str, *, timeout_seconds: Optional[float] = None
    ) -> Optional[str]:
        """Block until the human answers, or the wait times out.

        Returns the answer text, or ``None`` on timeout/cancellation. A timeout
        is not an error - the application simply stays in ``WAITING_FOR_USER``
        and resumes whenever the answer arrives.
        """
        async with self._lock:
            pending = self._answers.get(request_uid)
            if pending is None:
                # Recreated after a restart, or asked by another process.
                pending = PendingAnswer(request_uid=request_uid, application_id=None)
                self._answers[request_uid] = pending

        # The answer may already be in the database (delivered before we waited).
        stored = self.db.get_human_request(request_uid)
        if stored and stored.status == HumanRequestStatus.ANSWERED.value and stored.answer:
            return stored.answer

        try:
            await asyncio.wait_for(pending.event.wait(), timeout=timeout_seconds)
        except asyncio.TimeoutError:
            log.info("Still waiting on %s after timeout; leaving it pending", request_uid)
            return None

        return pending.answer

    async def deliver_answer(self, request_uid: str, answer: str) -> Optional[HumanRequest]:
        """Record the human's answer and wake whoever is waiting on it.

        Returns ``None`` if the request id is unknown or already resolved, so
        the caller can tell the user rather than silently dropping the answer.
        """
        request = self.db.get_human_request(request_uid)
        if request is None:
            log.warning("Answer for unknown request %s", request_uid)
            return None
        if request.status != HumanRequestStatus.PENDING.value:
            log.warning(
                "Answer for %s ignored - already %s", request_uid, request.status
            )
            return None

        updated = self.db.answer_human_request(request_uid, answer)
        async with self._lock:
            pending = self._answers.get(request_uid)
            if pending is not None:
                pending.answer = answer
                pending.event.set()

        log_event(
            "HUMAN_RESPONSE_RECEIVED", answer[:200],
            application_id=request.application_id, question_id=request_uid,
        )
        log.info("Received answer for %s", request_uid)
        return updated

    def pending_questions(self, application_id: Optional[int] = None) -> List[HumanRequest]:
        return self.db.pending_human_requests(application_id)

    def oldest_pending_question(self) -> Optional[HumanRequest]:
        """Used to route a bare reply that carries no question id."""
        pending = self.db.pending_human_requests()
        return pending[0] if pending else None

    # ================================================================== #
    # Approvals
    # ================================================================== #
    async def request_approval(self, application_id: int) -> PendingApproval:
        """Register an application as awaiting the human's decision."""
        async with self._lock:
            approval = PendingApproval(application_id=application_id)
            self._approvals[application_id] = approval
        log_event("APPROVAL_REQUESTED", application_id=application_id)
        return approval

    async def wait_for_approval(
        self, application_id: int, *, timeout_seconds: Optional[float] = None
    ) -> Optional[ApprovalDecision]:
        """Block until the human approves, skips, or the wait times out."""
        async with self._lock:
            approval = self._approvals.get(application_id)
            if approval is None:
                approval = PendingApproval(application_id=application_id)
                self._approvals[application_id] = approval

        try:
            await asyncio.wait_for(approval.event.wait(), timeout=timeout_seconds)
        except asyncio.TimeoutError:
            log.info(
                "Application %s still awaiting approval; leaving it queued", application_id
            )
            return None
        return approval.decision

    async def deliver_decision(
        self, application_id: int, decision: ApprovalDecision
    ) -> bool:
        """Record an APPROVE / SKIP / REVIEW decision and wake the worker."""
        app = self.db.get_application(application_id)
        if app is None:
            return False
        if app.status != AppState.READY_FOR_APPROVAL.value:
            log.warning(
                "Decision for application %s ignored - it is %s, not READY_FOR_APPROVAL",
                application_id, app.status,
            )
            return False

        async with self._lock:
            approval = self._approvals.get(application_id)
            if approval is None:
                approval = PendingApproval(application_id=application_id)
                self._approvals[application_id] = approval
            approval.decision = decision
            approval.event.set()

        log_event(f"APPROVAL_{decision.value}", application_id=application_id)
        log.info("Application %s: human chose %s", application_id, decision.value)
        return True

    # ================================================================== #
    # Crash recovery
    # ================================================================== #
    def recover(self) -> Dict[str, int]:
        """Reconcile the database after a restart.

        Rules:

        * ``SUBMITTING`` is ambiguous - the final click may have landed. These
          go to ``NEEDS_HUMAN_REVIEW``. We never re-click submit on a guess.
        * ``APPLYING`` was mid-form. Nothing was submitted, so it is safe to
          send back to ``READY`` and start the form over.
        * Human-blocked states are left exactly as they are; their questions
          are still pending and the answers arrive through the same commands.
        """
        counts = {"submitting_to_review": 0, "applying_requeued": 0, "left_waiting": 0}

        for app in self.db.list_applications_in_states(AMBIGUOUS_ON_RESTART):
            if app.status == AppState.SUBMITTING.value:
                self.db.transition_application(
                    app.id, AppState.NEEDS_HUMAN_REVIEW, force=True,
                    note=(
                        "Agent restarted while this application was mid-submit. "
                        "Cannot determine whether it went through; a blind retry "
                        "risks a duplicate. Needs your confirmation."
                    ),
                )
                counts["submitting_to_review"] += 1
                log_event("RECOVERY_AMBIGUOUS_SUBMIT", application_id=app.id)
            else:  # APPLYING - nothing was submitted, safe to restart the form
                self.db.transition_application(
                    app.id, AppState.READY, force=True,
                    note="Agent restarted mid-form; re-queued to start the form again.",
                )
                counts["applying_requeued"] += 1
                log_event("RECOVERY_REQUEUED", application_id=app.id)

        counts["left_waiting"] = len(self.db.list_applications_in_states(HUMAN_BLOCKED_STATES))

        expired = self.db.expire_stale_requests()
        if expired:
            log.info("Expired %d stale human requests", expired)

        # A stop request should not survive into the new run.
        self.clear_stop()

        log.info(
            "Crash recovery: %d ambiguous submits parked for review, %d re-queued, "
            "%d still waiting on you",
            counts["submitting_to_review"], counts["applying_requeued"], counts["left_waiting"],
        )
        log_event("RECOVERY_COMPLETE", metadata_counts=counts)
        return counts

    # ================================================================== #
    def snapshot(self) -> Dict[str, object]:
        """Current run state, for ``/status`` and ``/health``."""
        return {
            "paused": self.paused,
            "stopping": self.stopping,
            "search_started": self.search_started,
            "pending_questions": len(self.db.pending_human_requests()),
            "awaiting_approval": len(
                self.db.list_applications(AppState.READY_FOR_APPROVAL, limit=200)
            ),
            "in_memory_waits": len(self._answers),
        }
