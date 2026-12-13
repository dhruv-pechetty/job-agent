"""Telegram notification templates.

One function per notification type from the spec. Every template is a pure
string builder plus a thin send wrapper, so the wording is testable without a
network call.

Nothing here sends candidate data anywhere except the user's own chat.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, List, Optional, Sequence

from core.logging_setup import get_logger, log_event
from database.models import Application, HumanRequest, Job, JobScore
from telegram.client import InlineButton, TelegramClient

log = get_logger(__name__)


class NotificationType(str, Enum):
    NEW_HIGH_MATCH_JOB = "NEW_HIGH_MATCH_JOB"
    APPLICATION_STARTED = "APPLICATION_STARTED"
    HUMAN_INPUT_REQUIRED = "HUMAN_INPUT_REQUIRED"
    CAPTCHA_REQUIRED = "CAPTCHA_REQUIRED"
    APPLICATION_READY = "APPLICATION_READY"
    APPLICATION_SUBMITTED = "APPLICATION_SUBMITTED"
    APPLICATION_FAILED = "APPLICATION_FAILED"
    AGENT_ERROR = "AGENT_ERROR"
    #: Lifecycle, not a fault. Startup and shutdown used to be sent as
    #: AGENT_ERROR, which made "JOB AGENT ONLINE" show up in error counts and
    #: buried real failures among routine restarts.
    AGENT_ONLINE = "AGENT_ONLINE"
    AGENT_STOPPED = "AGENT_STOPPED"
    DAILY_SUMMARY = "DAILY_SUMMARY"
    WEEKLY_SUMMARY = "WEEKLY_SUMMARY"
    SESSION_EXPIRED = "SESSION_EXPIRED"


# --------------------------------------------------------------------------- #
# Templates
# --------------------------------------------------------------------------- #
def new_high_match_job(job: Job, score: JobScore | None = None) -> str:
    lines = [
        "NEW HIGH-MATCH JOB",
        "",
        f"Company:  {job.company}",
        f"Position: {job.title}",
        f"Location: {job.location or 'not stated'}",
        f"Match:    {job.match_score:.0f}%" if job.match_score is not None else "Match:    -",
        f"Source:   {job.source}",
        "",
        job.best_url,
    ]
    if score and score.reasoning:
        lines += ["", "Why:", _truncate(score.reasoning, 500)]
    if score and score.unknown_list:
        lines += ["", "Unknowns: " + "; ".join(score.unknown_list[:3])]
    return "\n".join(lines)


def application_started(job: Job, resume_name: str) -> str:
    return "\n".join([
        "APPLICATION STARTED",
        "",
        f"Company:  {job.company}",
        f"Position: {job.title}",
        f"Match:    {job.match_score:.0f}%" if job.match_score is not None else "Match:    -",
        f"Resume:   {resume_name}",
    ])


def human_input_required(
    request: HumanRequest, job: Job, *, score: Optional[float] = None
) -> str:
    """The core human-in-the-loop prompt."""
    lines = [
        "APPLICATION NEEDS YOUR INPUT",
        "",
        f"Company:     {job.company}",
        f"Position:    {job.title}",
        f"Match Score: {score:.0f}%" if score is not None else "Match Score: -",
        "",
        "Question:",
        request.question,
        "",
        "Why I need your input:",
        request.reason or "This is not covered by your verified answers.",
    ]
    if request.option_list:
        lines += ["", "Options: " + " / ".join(request.option_list[:8])]
    lines += [
        "",
        f"QUESTION_ID: {request.request_uid}",
        f"APPLICATION: #{request.application_id}",
        "",
        f"Reply with:  /answer {request.request_uid} <your answer>",
        "or just reply to this message with the answer.",
    ]
    return "\n".join(lines)


def captcha_required(job: Job, application_id: int, url: str) -> str:
    return "\n".join([
        "⚠️ HUMAN ACTION REQUIRED",
        "",
        "CAPTCHA / verification detected.",
        "",
        f"Company:  {job.company}",
        f"Position: {job.title}",
        f"URL:      {url}",
        "",
        f"Application #{application_id} has been paused.",
        "I will not attempt to bypass the check.",
        "",
        "Complete it yourself in the browser, then send:",
        f"/resume_app {application_id}",
    ])


def application_ready(
    job: Job,
    application: Application,
    *,
    resume_name: str,
    checks: Sequence[tuple[str, bool]],
    concerns: Sequence[str],
    cover_letter_generated: bool = True,
) -> str:
    """The pre-submission approval request."""
    check_lines = [f"{'✓' if ok else '✗'} {label}" for label, ok in checks]
    lines = [
        "APPLICATION READY FOR SUBMISSION",
        "",
        f"Company:  {job.company}",
        f"Position: {job.title}",
        f"Location: {job.location or 'not stated'}",
        f"Match:    {job.match_score:.0f}%" if job.match_score is not None else "Match:    -",
        f"Resume:   {resume_name}",
        f"Cover Letter: {'Generated' if cover_letter_generated else 'Not required'}",
        "",
        "Application Review:",
        *check_lines,
        "",
    ]
    if concerns:
        lines += ["Potential concerns:", *[f"- {c}" for c in concerns[:6]], ""]
    else:
        lines += ["Potential concerns: none identified", ""]
    lines += [
        f"APPLICATION: #{application.id}",
        job.best_url,
    ]
    return "\n".join(lines)


def approval_buttons(application_id: int) -> List[List[InlineButton]]:
    return [
        [
            InlineButton("APPROVE & SUBMIT", f"approve:{application_id}"),
            InlineButton("SKIP", f"skip:{application_id}"),
        ],
        [InlineButton("REVIEW", f"review:{application_id}")],
    ]


def application_submitted(
    job: Job, application: Application, *, confirmation_id: Optional[str] = None
) -> str:
    lines = [
        "✅ APPLICATION SUBMITTED",
        "",
        f"Company:  {job.company}",
        f"Position: {job.title}",
        f"Submitted: {application.submitted_at or 'just now'}",
    ]
    if confirmation_id:
        lines.append(f"Confirmation: {confirmation_id}")
    lines += ["", f"APPLICATION: #{application.id}"]
    return "\n".join(lines)


def application_needs_review(job: Job, application_id: int, reason: str) -> str:
    """Sent when we clicked submit but could not confirm the outcome."""
    return "\n".join([
        "⚠️ SUBMISSION UNCONFIRMED",
        "",
        f"Company:  {job.company}",
        f"Position: {job.title}",
        "",
        "I clicked submit but the page did not confirm it went through.",
        f"Detail: {reason}",
        "",
        "I will NOT retry - a blind retry risks a duplicate application.",
        "Please check the employer's site or your email, then send:",
        f"/submitted {application_id}   (it went through)",
        f"/reject {application_id}      (it did not)",
    ])


def application_failed(job: Job, application_id: int, error: str) -> str:
    return "\n".join([
        "❌ APPLICATION FAILED",
        "",
        f"Company:  {job.company}",
        f"Position: {job.title}",
        "",
        f"Error: {_truncate(error, 500)}",
        "",
        f"APPLICATION: #{application_id}",
    ])


def agent_error(message: str, context: str = "") -> str:
    lines = ["\U0001f6a8 AGENT ERROR", "", _truncate(message, 800)]
    if context:
        lines += ["", f"Context: {context}"]
    return "\n".join(lines)


def session_expired(source: str) -> str:
    return "\n".join([
        "\U0001f511 LOGIN REQUIRED",
        "",
        f"My session for {source} has expired or was never established.",
        "",
        "Run this on the server to sign in manually:",
        "  python scripts/setup_login.py",
        "",
        "I will not attempt to log in on your behalf.",
    ])


def daily_summary(stats: Dict[str, Any]) -> str:
    return "\n".join([
        "DAILY JOB AGENT REPORT",
        f"({stats.get('date', '')})",
        "",
        f"Jobs discovered:       {stats.get('discovered', 0)}",
        f"Jobs analyzed:         {stats.get('analyzed', 0)}",
        f"Qualified:             {stats.get('qualified', 0)}",
        f"Applications prepared: {stats.get('prepared', 0)}",
        f"Applications submitted:{stats.get('submitted', 0)}",
        f"Waiting for you:       {stats.get('waiting', 0)}",
        f"Skipped:               {stats.get('skipped', 0)}",
        "",
        f"Top match: {stats.get('top_match') or 'none today'}",
        f"Errors:    {stats.get('errors', 0)}",
    ])


def weekly_summary(stats: Dict[str, Any]) -> str:
    avg = stats.get("average_match_score")
    return "\n".join([
        "WEEKLY JOB AGENT REPORT",
        "",
        f"Total jobs tracked:     {stats.get('jobs_discovered', 0)}",
        f"Total applications:     {stats.get('applications_total', 0)}",
        f"Submitted:              {stats.get('applications_submitted', 0)}",
        f"Waiting on you:         {stats.get('applications_waiting_user', 0)}",
        f"Awaiting approval:      {stats.get('applications_awaiting_approval', 0)}",
        f"Average match score:    {avg:.1f}%" if avg else "Average match score:    -",
        "",
        f"Top match: {stats.get('top_job') or 'none'}",
    ])


# --------------------------------------------------------------------------- #
# Sender
# --------------------------------------------------------------------------- #
@dataclass
class Notifier:
    """Sends notifications and records that they were sent."""

    client: TelegramClient

    async def send(
        self,
        notification_type: NotificationType | str,
        text: str,
        *,
        buttons: Optional[List[List[InlineButton]]] = None,
        application_id: Optional[int] = None,
        job_id: Optional[int] = None,
        silent: bool = False,
    ) -> Optional[Dict[str, Any]]:
        type_name = (
            notification_type.value
            if isinstance(notification_type, NotificationType)
            else str(notification_type)
        )
        if not self.client.configured:
            log.warning("Telegram not configured; %s notification not sent", type_name)
            return None
        try:
            result = await self.client.send(text, buttons=buttons, silent=silent)
        except Exception as exc:  # noqa: BLE001 - a failed notification must not kill a run
            log.error("Could not send %s notification: %s", type_name, exc)
            return None
        log_event(f"NOTIFY_{type_name}", text.split("\n")[0],
                  application_id=application_id, job_id=job_id)
        return result


def _truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."
