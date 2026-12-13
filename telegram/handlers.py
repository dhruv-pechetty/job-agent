"""Telegram command handlers.

Each handler takes the parsed command and returns the text to send back (plus
optional buttons). Handlers are deliberately thin and synchronous where they
can be, so they are easy to test without a network.

Authorisation: every update is checked against ``TELEGRAM_CHAT_ID``. Messages
from any other chat are ignored - this bot only takes orders from its owner.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.config import get_settings, save_settings_field
from core.logging_setup import get_logger
from core.states import AppState
from agent.state_manager import ApprovalDecision, StateManager
from database.database import Database
from telegram.client import InlineButton

log = get_logger(__name__)

Reply = Tuple[str, Optional[List[List[InlineButton]]]]


@dataclass
class CommandContext:
    """Everything a handler is allowed to touch."""

    db: Database
    state: StateManager
    args: List[str]
    raw_text: str
    chat_id: str
    reply_to_text: str = ""


HELP_TEXT = """JOB AGENT COMMANDS

Status and review
  /start          Agent status and safety settings
  /status         Live counts: found, qualified, running, waiting, submitted
  /jobs           Recent qualified jobs
  /top            Highest-scoring jobs
  /applications   Recent applications
  /pending        Everything waiting on you

Control
  /pause          Stop starting new applications
  /resume         Resume processing
  /stop           Stop workers safely after the current step
  /search [terms] Run a job search now
  /threshold <n>  Change the minimum match score

Human-in-the-loop
  /answer <QID> <text>   Answer a question (e.g. /answer Q-2026-00042 Yes)
  /approve <app_id>      Approve and submit an application
  /reject <app_id>       Reject an application
  /submitted <app_id>    Confirm an unconfirmed submission did go through
  /resume_app <app_id>   Resume after you cleared a CAPTCHA

You can also just reply to a question message with the answer.

  /help           This message

START JOB SEARCH   Authorise the agent to begin discovery (required once)"""


# --------------------------------------------------------------------------- #
# Handlers
# --------------------------------------------------------------------------- #
def handle_start(ctx: CommandContext) -> Reply:
    settings = get_settings()
    snapshot = ctx.state.snapshot()
    stats = ctx.db.stats()
    lines = [
        "JOB AGENT",
        "",
        f"Search authorised: {'YES' if snapshot['search_started'] else 'NO - send START JOB SEARCH'}",
        f"Paused:            {'YES' if snapshot['paused'] else 'no'}",
        "",
        "Safety settings",
        f"  Test mode:       {settings.test_mode}",
        f"  Auto submit:     {settings.auto_submit}",
        f"  Require approval:{settings.require_approval}",
        f"  Match threshold: {settings.min_match_score}%",
        f"  Daily cap:       {settings.max_daily_applications}",
        "",
        settings.describe_safety(),
        "",
        f"Jobs tracked: {stats['jobs_discovered']}   Applications: {stats['applications_total']}",
        f"Waiting on you: {stats['applications_waiting_user'] + stats['applications_awaiting_approval']}",
        "",
        "/help for the full command list",
    ]
    return "\n".join(lines), None


def handle_status(ctx: CommandContext) -> Reply:
    stats = ctx.db.stats()
    snapshot = ctx.state.snapshot()
    avg = stats.get("average_match_score")
    lines = [
        "AGENT STATUS",
        "",
        f"Jobs found:      {stats['jobs_discovered']}",
        f"Jobs analyzed:   {stats['jobs_analyzed']}",
        f"Jobs qualified:  {stats['jobs_qualified']}",
        f"Jobs skipped:    {stats['jobs_skipped']}",
        "",
        f"Applications running:   {stats['applications_applying']}",
        f"Waiting for your input: {stats['applications_waiting_user']}",
        f"Awaiting approval:      {stats['applications_awaiting_approval']}",
        f"Submitted:              {stats['applications_submitted']} ({stats['applications_submitted_today']} today)",
        f"Failed:                 {stats['applications_failed']}",
        f"CAPTCHA blocked:        {stats['captcha_blocked']}",
        f"Needs review:           {stats['needs_review']}",
        "",
        f"Open questions:  {stats['pending_questions']}",
        f"Resumes loaded:  {stats['resumes']}",
        f"Verified answers:{stats['verified_answers']}",
        f"Average match:   {avg:.1f}%" if avg else "Average match:   -",
        f"Errors (24h):    {stats['errors_24h']}",
        "",
        f"Paused: {snapshot['paused']}   Stopping: {snapshot['stopping']}",
    ]
    return "\n".join(lines), None


def handle_jobs(ctx: CommandContext) -> Reply:
    limit = _int_arg(ctx.args, 0, default=10)
    jobs = ctx.db.list_jobs(status="QUALIFIED", limit=limit)
    if not jobs:
        return "No qualified jobs yet. Run /search or wait for the next scheduled run.", None
    lines = [f"QUALIFIED JOBS ({len(jobs)})", ""]
    for job in jobs:
        score = f"{job.match_score:.0f}%" if job.match_score is not None else " -- "
        lines.append(f"{score}  {job.title}")
        lines.append(f"       {job.company} - {job.location or 'location not stated'}")
        lines.append(f"       {job.best_url}")
        lines.append("")
    return "\n".join(lines), None


def handle_top(ctx: CommandContext) -> Reply:
    limit = _int_arg(ctx.args, 0, default=10)
    jobs = ctx.db.top_jobs(limit=limit)
    jobs = [j for j in jobs if j.match_score is not None]
    if not jobs:
        return "Nothing scored yet.", None
    lines = [f"TOP {len(jobs)} MATCHES", ""]
    for job in jobs:
        lines.append(f"{job.match_score:5.1f}%  {job.title}")
        lines.append(f"        {job.company} - {job.location or '-'}")
    return "\n".join(lines), None


def handle_applications(ctx: CommandContext) -> Reply:
    limit = _int_arg(ctx.args, 0, default=15)
    apps = ctx.db.list_applications(limit=limit)
    if not apps:
        return "No applications yet.", None
    lines = [f"RECENT APPLICATIONS ({len(apps)})", ""]
    for app in apps:
        job = ctx.db.get_job(app.job_id)
        label = job.summary() if job else f"job #{app.job_id}"
        lines.append(f"#{app.id:<4} {app.status:<20} {label}")
        if app.confirmation_id:
            lines.append(f"      confirmation: {app.confirmation_id}")
    return "\n".join(lines), None


def handle_pending(ctx: CommandContext) -> Reply:
    """Everything blocked on the human, questions and approvals alike."""
    questions = ctx.db.pending_human_requests()
    approvals = ctx.db.list_applications(AppState.READY_FOR_APPROVAL, limit=50)
    captcha = ctx.db.list_applications(AppState.CAPTCHA_REQUIRED, limit=50)
    review = ctx.db.list_applications(AppState.NEEDS_HUMAN_REVIEW, limit=50)

    if not (questions or approvals or captcha or review):
        return "Nothing is waiting on you.", None

    lines = ["WAITING ON YOU", ""]
    if questions:
        lines.append(f"Questions ({len(questions)}):")
        for req in questions[:10]:
            job = _job_for_application(ctx.db, req.application_id)
            lines.append(f"  {req.request_uid}  {job}")
            lines.append(f"    {req.question[:150]}")
            lines.append(f"    -> /answer {req.request_uid} <your answer>")
        lines.append("")
    if approvals:
        lines.append(f"Awaiting approval ({len(approvals)}):")
        for app in approvals[:10]:
            lines.append(f"  #{app.id}  {_job_for_application(ctx.db, app.id)}")
            lines.append(f"    -> /approve {app.id}   or   /reject {app.id}")
        lines.append("")
    if captcha:
        lines.append(f"Blocked by CAPTCHA ({len(captcha)}):")
        for app in captcha[:10]:
            lines.append(f"  #{app.id}  {_job_for_application(ctx.db, app.id)}")
            lines.append(f"    -> clear it in the browser, then /resume_app {app.id}")
        lines.append("")
    if review:
        lines.append(f"Unconfirmed submissions ({len(review)}):")
        for app in review[:10]:
            lines.append(f"  #{app.id}  {_job_for_application(ctx.db, app.id)}")
            lines.append(f"    -> /submitted {app.id}   or   /reject {app.id}")
    return "\n".join(lines), None


def handle_pause(ctx: CommandContext) -> Reply:
    ctx.state.pause("via Telegram")
    return "Paused. No new applications will start.\nIn-flight applications finish their current step.\n/resume to continue.", None


def handle_resume(ctx: CommandContext) -> Reply:
    ctx.state.resume()
    return "Resumed.", None


def handle_stop(ctx: CommandContext) -> Reply:
    ctx.state.request_stop()
    return (
        "Stopping. Workers will finish their current step and exit.\n"
        "Nothing in flight will be submitted.\n"
        "Restart the process to resume; state is preserved."
    ), None


def handle_threshold(ctx: CommandContext) -> Reply:
    if not ctx.args:
        return f"Current match threshold: {get_settings().min_match_score}%\nUsage: /threshold 80", None
    try:
        value = int(ctx.args[0])
    except ValueError:
        return f"'{ctx.args[0]}' is not a number. Usage: /threshold 80", None
    if not 0 <= value <= 100:
        return "Threshold must be between 0 and 100.", None
    save_settings_field("min_match_score", value)
    return f"Match threshold is now {value}%.\nJobs below this are skipped.", None


def handle_help(ctx: CommandContext) -> Reply:
    return HELP_TEXT, None


# --------------------------------------------------------------------------- #
# Human-in-the-loop commands (async - they wake waiting workers)
# --------------------------------------------------------------------------- #
async def handle_answer(ctx: CommandContext) -> Reply:
    """``/answer Q-2026-00042 Yes`` - deliver an answer to a waiting worker."""
    if len(ctx.args) < 2:
        pending = ctx.state.pending_questions()
        if not pending:
            return "Usage: /answer <QUESTION_ID> <your answer>\nNo questions are open right now.", None
        listing = "\n".join(f"  {r.request_uid}  {r.question[:70]}" for r in pending[:5])
        return f"Usage: /answer <QUESTION_ID> <your answer>\n\nOpen questions:\n{listing}", None

    uid = ctx.args[0].strip().upper()
    answer = " ".join(ctx.args[1:]).strip()

    request = ctx.db.get_human_request(uid)
    if request is None:
        return f"I don't have a question with id {uid}. Send /pending to see open questions.", None
    if request.status != "PENDING":
        return f"{uid} was already {request.status.lower()}.\nStored answer: {request.answer}", None

    # Validate the answer against the options, if the field had any.
    options = request.option_list
    if options and not _answer_fits(answer, options):
        return (
            f"That answer doesn't match the available options for {uid}.\n\n"
            f"Question: {request.question}\n"
            f"Options: {' / '.join(options)}\n\n"
            "Please reply with one of those."
        ), None

    updated = await ctx.state.deliver_answer(uid, answer)
    if updated is None:
        return f"Could not record that answer for {uid}.", None

    job = _job_for_application(ctx.db, request.application_id)
    return (
        f"Recorded for {uid}: {answer}\n\n"
        f"{job}\n"
        "Resuming that application now."
    ), None


async def handle_approve(ctx: CommandContext) -> Reply:
    app_id = _int_arg(ctx.args, 0)
    if app_id is None:
        waiting = ctx.db.list_applications(AppState.READY_FOR_APPROVAL, limit=10)
        if not waiting:
            return "Usage: /approve <application_id>\nNothing is awaiting approval.", None
        listing = "\n".join(f"  #{a.id}  {_job_for_application(ctx.db, a.id)}" for a in waiting)
        return f"Usage: /approve <application_id>\n\nAwaiting approval:\n{listing}", None

    app = ctx.db.get_application(app_id)
    if app is None:
        return f"No application #{app_id}.", None
    if app.status != AppState.READY_FOR_APPROVAL.value:
        return (
            f"Application #{app_id} is {app.status}, not awaiting approval.\n"
            "Nothing to approve."
        ), None

    settings = get_settings()
    if settings.test_mode:
        return (
            f"TEST_MODE is on, so I will not submit application #{app_id}.\n"
            "Set TEST_MODE=false in .env to allow real submissions."
        ), None

    ok = await ctx.state.deliver_decision(app_id, ApprovalDecision.APPROVE)
    if not ok:
        return f"Could not approve #{app_id}.", None
    return f"Approved #{app_id}. Submitting now - I'll confirm when the page does.", None


async def handle_reject(ctx: CommandContext) -> Reply:
    app_id = _int_arg(ctx.args, 0)
    if app_id is None:
        return "Usage: /reject <application_id>", None
    app = ctx.db.get_application(app_id)
    if app is None:
        return f"No application #{app_id}.", None

    if app.status == AppState.READY_FOR_APPROVAL.value:
        await ctx.state.deliver_decision(app_id, ApprovalDecision.SKIP)
        return f"Rejected #{app_id}. It will not be submitted.", None

    try:
        ctx.db.transition_application(
            app_id, AppState.REJECTED, note="Rejected by you via Telegram", force=True
        )
    except Exception as exc:  # noqa: BLE001
        return f"Could not reject #{app_id}: {exc}", None
    return f"Application #{app_id} marked REJECTED.", None


def handle_submitted(ctx: CommandContext) -> Reply:
    """Confirm that an unconfirmed submission actually went through."""
    app_id = _int_arg(ctx.args, 0)
    if app_id is None:
        return "Usage: /submitted <application_id> [confirmation_id]", None
    app = ctx.db.get_application(app_id)
    if app is None:
        return f"No application #{app_id}.", None
    if app.status != AppState.NEEDS_HUMAN_REVIEW.value:
        return f"Application #{app_id} is {app.status}; nothing to confirm.", None

    confirmation = ctx.args[1] if len(ctx.args) > 1 else None
    ctx.db.transition_application(
        app_id, AppState.SUBMITTED, note="You confirmed this submission went through"
    )
    if confirmation:
        ctx.db.update_application(app_id, confirmation_id=confirmation)
    return f"Recorded #{app_id} as SUBMITTED. I will not apply to that job again.", None


def handle_resume_app(ctx: CommandContext) -> Reply:
    """Re-queue an application after the human cleared a CAPTCHA."""
    app_id = _int_arg(ctx.args, 0)
    if app_id is None:
        return "Usage: /resume_app <application_id>", None
    app = ctx.db.get_application(app_id)
    if app is None:
        return f"No application #{app_id}.", None
    if app.status != AppState.CAPTCHA_REQUIRED.value:
        return f"Application #{app_id} is {app.status}, not CAPTCHA-blocked.", None
    ctx.db.transition_application(
        app_id, AppState.APPLYING, note="You cleared the CAPTCHA; resuming"
    )
    return f"Resuming application #{app_id}.", None


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #
SYNC_COMMANDS: Dict[str, Callable[[CommandContext], Reply]] = {
    "start": handle_start,
    "status": handle_status,
    "jobs": handle_jobs,
    "top": handle_top,
    "applications": handle_applications,
    "pending": handle_pending,
    "pause": handle_pause,
    "resume": handle_resume,
    "stop": handle_stop,
    "threshold": handle_threshold,
    "help": handle_help,
    "submitted": handle_submitted,
    "resume_app": handle_resume_app,
}

ASYNC_COMMANDS: Dict[str, Callable[[CommandContext], Any]] = {
    "answer": handle_answer,
    "approve": handle_approve,
    "reject": handle_reject,
}


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def parse_command(text: str) -> Tuple[Optional[str], List[str]]:
    """Split ``/answer Q-1 Yes please`` into ``("answer", ["Q-1", "Yes", "please"])``."""
    text = (text or "").strip()
    if not text.startswith("/"):
        return None, []
    try:
        parts = shlex.split(text)
    except ValueError:
        parts = text.split()
    if not parts:
        return None, []
    command = parts[0][1:].lower()
    # Telegram appends @botname in group chats.
    command = command.split("@")[0]
    return command, parts[1:]


def _int_arg(args: List[str], index: int, default: Optional[int] = None) -> Optional[int]:
    if len(args) <= index:
        return default
    raw = args[index].lstrip("#")
    try:
        return int(raw)
    except ValueError:
        return default


def _job_for_application(db: Database, application_id: Optional[int]) -> str:
    if application_id is None:
        return "(no application)"
    app = db.get_application(application_id)
    if app is None:
        return f"(application #{application_id} not found)"
    job = db.get_job(app.job_id)
    return job.summary() if job else f"(job #{app.job_id})"


def _answer_fits(answer: str, options: List[str]) -> bool:
    """Whether a free-text answer maps onto one of the offered options."""
    answer_l = answer.strip().lower()
    for option in options:
        option_l = str(option).strip().lower()
        if answer_l == option_l or answer_l in option_l or option_l in answer_l:
            return True
    if answer_l in {"yes", "y", "no", "n"}:
        prefix = "y" if answer_l.startswith("y") else "n"
        return any(str(o).strip().lower().startswith(prefix) for o in options)
    return False
