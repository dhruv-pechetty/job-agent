"""Application state machine.

Every application row in the database carries a state from :class:`AppState`.
Transitions are declared explicitly in :data:`ALLOWED_TRANSITIONS` so that an
illegal move (for example ``SUBMITTED -> APPLYING``) raises instead of silently
corrupting history.

Two properties matter for crash recovery:

``TERMINAL_STATES``
    Nothing further happens to these applications.

``RESUMABLE_STATES``
    After a restart these can be safely picked back up by a worker.

``AMBIGUOUS_ON_RESTART``
    We crashed mid-flight and cannot tell whether a click landed. These are
    never auto-resumed - they go to a human.
"""

from __future__ import annotations

from enum import Enum
from typing import Dict, Set

from core.errors import InvalidStateTransition


class AppState(str, Enum):
    """Lifecycle of a single job application."""

    DISCOVERED = "DISCOVERED"
    ANALYZING = "ANALYZING"
    QUALIFIED = "QUALIFIED"
    SKIPPED = "SKIPPED"
    READY = "READY"
    APPLYING = "APPLYING"
    WAITING_FOR_USER = "WAITING_FOR_USER"
    READY_FOR_APPROVAL = "READY_FOR_APPROVAL"
    SUBMITTING = "SUBMITTING"
    SUBMITTED = "SUBMITTED"
    FAILED = "FAILED"
    CAPTCHA_REQUIRED = "CAPTCHA_REQUIRED"
    REJECTED = "REJECTED"
    WITHDRAWN = "WITHDRAWN"
    NEEDS_HUMAN_REVIEW = "NEEDS_HUMAN_REVIEW"
    #: Surfaced to the human to apply themselves - the source lists the job but
    #: keeps its apply button behind a login, so there is no form to drive.
    #: Terminal: the agent has done everything it can for this posting.
    MANUAL_APPLY = "MANUAL_APPLY"

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.value


ALLOWED_TRANSITIONS: Dict[AppState, Set[AppState]] = {
    AppState.DISCOVERED: {AppState.ANALYZING, AppState.SKIPPED, AppState.REJECTED},
    AppState.ANALYZING: {AppState.QUALIFIED, AppState.SKIPPED, AppState.FAILED},
    AppState.QUALIFIED: {AppState.READY, AppState.SKIPPED, AppState.REJECTED},
    AppState.READY: {AppState.APPLYING, AppState.SKIPPED, AppState.REJECTED, AppState.FAILED},
    AppState.APPLYING: {
        AppState.WAITING_FOR_USER,
        AppState.MANUAL_APPLY,
        AppState.READY_FOR_APPROVAL,
        AppState.CAPTCHA_REQUIRED,
        AppState.FAILED,
        AppState.REJECTED,
        AppState.NEEDS_HUMAN_REVIEW,
        # A transient failure returns the application to the queue.
        AppState.READY,
    },
    AppState.WAITING_FOR_USER: {
        AppState.APPLYING,
        AppState.REJECTED,
        AppState.FAILED,
        AppState.WITHDRAWN,
    },
    AppState.READY_FOR_APPROVAL: {
        AppState.SUBMITTING,
        AppState.REJECTED,
        AppState.WITHDRAWN,
        AppState.WAITING_FOR_USER,
        AppState.FAILED,
    },
    AppState.SUBMITTING: {
        AppState.SUBMITTED,
        AppState.FAILED,
        AppState.CAPTCHA_REQUIRED,
        AppState.NEEDS_HUMAN_REVIEW,
    },
    AppState.CAPTCHA_REQUIRED: {
        AppState.APPLYING,
        AppState.WITHDRAWN,
        AppState.FAILED,
        AppState.NEEDS_HUMAN_REVIEW,
    },
    AppState.NEEDS_HUMAN_REVIEW: {
        AppState.READY_FOR_APPROVAL,
        AppState.SUBMITTED,
        AppState.WITHDRAWN,
        AppState.FAILED,
        AppState.REJECTED,
    },
    AppState.FAILED: {AppState.READY, AppState.WITHDRAWN, AppState.NEEDS_HUMAN_REVIEW},
    # Terminal
    AppState.MANUAL_APPLY: set(),
    AppState.SUBMITTED: set(),
    AppState.SKIPPED: set(),
    AppState.REJECTED: set(),
    AppState.WITHDRAWN: set(),
}

TERMINAL_STATES: Set[AppState] = {
    AppState.SUBMITTED,
    AppState.SKIPPED,
    AppState.REJECTED,
    AppState.WITHDRAWN,
    # Handed to the human with a link. Must be terminal: parking it in
    # WAITING_FOR_USER instead made the queue treat it as a question whose
    # answer had arrived, so it was re-picked and re-notified every 35
    # seconds - 11 identical Telegram messages for one job.
    AppState.MANUAL_APPLY,
}

#: States a worker may safely pick back up after a restart.
RESUMABLE_STATES: Set[AppState] = {
    AppState.DISCOVERED,
    AppState.ANALYZING,
    AppState.QUALIFIED,
    AppState.READY,
    AppState.FAILED,
}

#: States that were mid-flight when we died. A human decides what happened.
#: ``SUBMITTING`` is the dangerous one: the final click may or may not have
#: landed, and we never re-click submit on a guess.
AMBIGUOUS_ON_RESTART: Set[AppState] = {
    AppState.APPLYING,
    AppState.SUBMITTING,
}

#: States that are simply waiting on the human and survive a restart untouched.
HUMAN_BLOCKED_STATES: Set[AppState] = {
    AppState.WAITING_FOR_USER,
    AppState.READY_FOR_APPROVAL,
    AppState.CAPTCHA_REQUIRED,
    AppState.NEEDS_HUMAN_REVIEW,
}


def can_transition(current: AppState, target: AppState) -> bool:
    """Return whether ``current -> target`` is a declared transition."""
    return target in ALLOWED_TRANSITIONS.get(current, set())


def assert_transition(current: AppState, target: AppState) -> None:
    """Raise :class:`InvalidStateTransition` unless the move is allowed."""
    if not can_transition(current, target):
        raise InvalidStateTransition(
            f"Cannot move application from {current.value} to {target.value}. "
            f"Allowed: {sorted(s.value for s in ALLOWED_TRANSITIONS.get(current, set())) or 'none (terminal)'}"
        )


def is_terminal(state: AppState) -> bool:
    return state in TERMINAL_STATES


class JobState(str, Enum):
    """Lifecycle of a discovered job posting (distinct from an application)."""

    DISCOVERED = "DISCOVERED"
    ANALYZING = "ANALYZING"
    QUALIFIED = "QUALIFIED"
    SKIPPED = "SKIPPED"
    QUEUED = "QUEUED"
    APPLIED = "APPLIED"
    CLOSED = "CLOSED"

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.value


class HumanRequestStatus(str, Enum):
    """Lifecycle of a question we asked the human."""

    PENDING = "PENDING"
    ANSWERED = "ANSWERED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.value
