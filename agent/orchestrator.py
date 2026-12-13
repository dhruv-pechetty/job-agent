"""The orchestrator.

Owns the long-running tasks and the work queue:

* a **discovery** pass that finds jobs,
* a **scoring** pass that ranks them and drops anything below threshold or
  failing a hard requirement,
* a pool of **application workers** that each drive one application at a time,
* the **Telegram** bot loop,
* the **scheduler**.

Concurrency rule that matters: one blocked application must never block the
others. A worker that hits ``WAITING_FOR_USER`` releases its slot and moves on;
the application is picked back up on a later pass once the answer arrives.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence

from core.config import Settings, ensure_directories, get_settings
from core.logging_setup import get_logger, log_event
from core.states import AppState, JobState
from agent.application_agent import ApplicationAgent, ApplicationOutcome
from agent.candidate import CandidateProfile, load_candidate
from agent.claude_client import ClaudeClient, get_claude
from agent.job_finder import JobFinder
from agent.job_matcher import JobMatcher
from agent.state_manager import StateManager
from browser.browser_manager import BrowserManager
from database.database import Database, get_db
from database.models import Job
from telegram import notifications
from telegram.bot import TelegramBot
from telegram.client import TelegramClient, get_telegram
from telegram.notifications import NotificationType, Notifier

log = get_logger(__name__)

#: States a worker may pick up and drive forward.
QUEUEABLE = (AppState.READY, AppState.QUALIFIED)


@dataclass
class CycleReport:
    """What one full discover-score-apply cycle did."""

    discovered: int = 0
    scored: int = 0
    qualified: int = 0
    skipped: int = 0
    applications_started: int = 0
    outcomes: List[ApplicationOutcome] = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"discovered={self.discovered} scored={self.scored} "
            f"qualified={self.qualified} skipped={self.skipped} "
            f"applied={self.applications_started}"
        )


class Orchestrator:
    """Wires every component together and runs the agent."""

    def __init__(
        self,
        *,
        db: Optional[Database] = None,
        settings: Optional[Settings] = None,
        candidate: Optional[CandidateProfile] = None,
        telegram: Optional[TelegramClient] = None,
        claude: Optional[ClaudeClient] = None,
    ) -> None:
        ensure_directories()
        self.settings = settings or get_settings()
        self.db = db or get_db()
        self.candidate = candidate or load_candidate()
        self.claude = claude if claude is not None else get_claude()
        self.telegram = telegram if telegram is not None else get_telegram()

        self.state = StateManager(self.db)
        self.notifier = Notifier(self.telegram)
        self.browser = BrowserManager()
        self.matcher = JobMatcher(self.candidate, self.settings, self.claude)
        self.finder = JobFinder(
            self.db, self.candidate, self.settings,
            # Lets discovery open a tab per browser source so they run
            # side by side instead of taking turns with one window.
            page_factory=self._new_discovery_page,
            # Only wait for a sign-in when there is a visible window to sign in
            # to. In headless mode nobody can see the tab, so waiting would
            # just stall the run.
            login_grace_seconds=(
                0 if self.settings.browser_headless
                else self.settings.login_grace_seconds
            ),
            on_login_needed=self._notify_login_needed,
        )

        self.bot = TelegramBot(
            self.telegram, self.db, self.state,
            on_start_search=self._on_start_search,
            on_manual_search=self._on_manual_search,
        )

        self._tasks: List[asyncio.Task] = []
        self._application_semaphore = asyncio.Semaphore(
            self.settings.max_concurrent_applications
        )
        self._last_submission_at: Optional[datetime] = None
        self._shutdown = asyncio.Event()

    # ================================================================== #
    # Lifecycle
    # ================================================================== #
    async def start(self, *, run_scheduler: bool = True) -> None:
        """Start the agent and block until shutdown."""
        log.info("Starting orchestrator. %s", self.settings.describe_safety())

        recovery = self.state.recover()
        if recovery["submitting_to_review"]:
            await self.notifier.send(
                NotificationType.AGENT_ERROR,
                notifications.agent_error(
                    f"After restart, {recovery['submitting_to_review']} application(s) were "
                    "mid-submit and I cannot tell whether they went through. "
                    "I will not retry them. Send /pending to review.",
                    context="crash recovery",
                ),
            )

        self._tasks.append(asyncio.create_task(self.bot.run(), name="telegram"))

        if run_scheduler:
            from scheduler.scheduler import Scheduler

            scheduler = Scheduler(self)
            self._tasks.append(asyncio.create_task(scheduler.run(), name="scheduler"))

        self._tasks.append(asyncio.create_task(self._application_loop(), name="applications"))

        if not self.state.search_started:
            log.info("Waiting for authorisation - send 'START JOB SEARCH' in Telegram")
            await self.notifier.send(
                NotificationType.AGENT_ONLINE,
                "JOB AGENT ONLINE\n\n"
                f"{self.settings.describe_safety()}\n\n"
                "Discovery is not running yet.\n"
                "Send:  START JOB SEARCH\n\n"
                "/help for everything else.",
                silent=True,
            )

        try:
            await self._shutdown.wait()
        finally:
            await self.shutdown()

    async def shutdown(self) -> None:
        """Stop every task and close resources."""
        log.info("Shutting down")
        self.bot.stop()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._tasks.clear()
        await self.browser.stop()
        await self.telegram.close()
        log.info("Shutdown complete")

    def request_shutdown(self) -> None:
        self._shutdown.set()

    # ================================================================== #
    # Telegram callbacks
    # ================================================================== #
    def _on_start_search(self) -> Any:
        return self.run_cycle()

    def _on_manual_search(self, terms: List[str]) -> Any:
        return self.run_cycle(titles=terms or None, notify=True)

    # ================================================================== #
    # The cycle
    # ================================================================== #
    async def _notify_login_needed(self, source_name: str, seconds: int) -> None:
        """Tell the user which site needs a sign-in, and how long they have."""
        await self.notifier.send(
            NotificationType.SESSION_EXPIRED,
            f"SIGN IN NEEDED - {source_name}\n\n"
            f"A browser tab is open on the {source_name} login page.\n"
            f"Sign in there within {seconds // 60} minute(s) and I will carry on "
            "with that source automatically.\n\n"
            "I never type credentials myself. If you miss the window I will "
            "skip this source and keep going with the others.",
        )

    async def _new_discovery_page(self) -> Any:
        """Open one browser tab for a discovery source.

        Started lazily so a run with only API sources never launches a browser.
        """
        if not self.browser.is_running:
            await self.browser.start()
        return await self.browser.new_page()

    async def run_cycle(
        self, *, titles: Optional[Sequence[str]] = None, notify: bool = False
    ) -> CycleReport:
        """One discovery + scoring pass. Applications run in their own loop."""
        report = CycleReport()

        if not self.state.search_started:
            log.info("Cycle skipped - discovery is not authorised yet")
            return report
        if self.state.paused:
            log.info("Cycle skipped - agent is paused")
            return report

        # ---- discovery -----------------------------------------------
        needs_browser = any(s.kind == "browser" for s in self.finder.sources)
        page = None
        try:
            if needs_browser:
                await self.browser.start()
                page = await self.browser.new_page()

            discovery = await self.finder.discover(titles=titles, browser_page=page)
            report.discovered = discovery.new

            if discovery.blocked_sources:
                for source in discovery.blocked_sources:
                    await self.notifier.send(
                        NotificationType.SESSION_EXPIRED,
                        notifications.session_expired(source),
                        # Not silent: an expired login blocks that source entirely
                        # until you re-authenticate. Waiting for the user to happen
                        # to open Telegram means discovery quietly runs degraded.
                    )
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception:  # noqa: BLE001
                    pass

        # ---- scoring --------------------------------------------------
        pending = self.db.list_jobs(status=JobState.DISCOVERED.value, limit=200)
        for job in pending:
            if self.state.stopping:
                break
            scored = await self._score_job(job)
            report.scored += 1
            if scored:
                report.qualified += 1
            else:
                report.skipped += 1

        log.info("Cycle complete: %s", report.summary())
        log_event("CYCLE_COMPLETE", report.summary())

        if notify:
            await self.notifier.send(
                NotificationType.NEW_HIGH_MATCH_JOB,
                f"SEARCH COMPLETE\n\n"
                f"New jobs found: {report.discovered}\n"
                f"Scored: {report.scored}\n"
                f"Qualified: {report.qualified}\n"
                f"Skipped: {report.skipped}\n\n"
                "/top to see the best matches.",
            )
        return report

    # ------------------------------------------------------------------ #
    async def _score_job(self, job: Job) -> bool:
        """Score one job and decide whether it becomes an application."""
        self.db.set_job_status(job.id, JobState.ANALYZING)  # type: ignore[arg-type]

        # Scoring is CPU/IO-bound in the SDK; keep the event loop responsive.
        breakdown = await asyncio.to_thread(self.matcher.score, job)
        self.db.save_score(job.id, breakdown)  # type: ignore[arg-type]
        log_event("JOB_SCORED", f"{breakdown.total:.0f} ({breakdown.label})",
                  job_id=job.id, company=job.company)

        if breakdown.hard_fails:
            self.db.set_job_status(job.id, JobState.SKIPPED)  # type: ignore[arg-type]
            self.db.record_event(
                "JOB_SKIPPED", "; ".join(breakdown.hard_fails[:3]),
                job_id=job.id, metadata={"score": breakdown.total},
            )
            return False

        if breakdown.total < self.settings.min_match_score:
            self.db.set_job_status(job.id, JobState.SKIPPED)  # type: ignore[arg-type]
            self.db.record_event(
                "JOB_SKIPPED",
                f"{breakdown.total:.0f}% below {self.settings.min_match_score}% threshold",
                job_id=job.id,
            )
            return False

        # Qualified - create the application and queue it.
        self.db.set_job_status(job.id, JobState.QUALIFIED)  # type: ignore[arg-type]
        app = self.db.create_application(job.id)  # type: ignore[arg-type]
        if app.status == AppState.DISCOVERED.value:
            self.db.transition_application(app.id, AppState.ANALYZING)  # type: ignore[arg-type]
            self.db.transition_application(app.id, AppState.QUALIFIED)  # type: ignore[arg-type]
            self.db.transition_application(app.id, AppState.READY)  # type: ignore[arg-type]

        refreshed = self.db.get_job(job.id)  # type: ignore[arg-type]
        score = self.db.get_score(job.id)  # type: ignore[arg-type]
        if refreshed and breakdown.total >= 85:
            await self.notifier.send(
                NotificationType.NEW_HIGH_MATCH_JOB,
                notifications.new_high_match_job(refreshed, score),
                job_id=job.id, silent=True,
            )
        return True

    # ================================================================== #
    # Application workers
    # ================================================================== #
    async def _application_loop(self) -> None:
        """Continuously pull queued applications and run them concurrently."""
        log.info(
            "Application loop running (max %d concurrent)",
            self.settings.max_concurrent_applications,
        )
        in_flight: Dict[int, asyncio.Task] = {}

        while not self._shutdown.is_set():
            try:
                if self.state.stopping:
                    log.info("Stop requested - application loop draining")
                    break
                if self.state.paused or not self.state.search_started:
                    await asyncio.sleep(5)
                    continue

                # Reap finished workers.
                for app_id in [i for i, t in in_flight.items() if t.done()]:
                    task = in_flight.pop(app_id)
                    try:
                        outcome = task.result()
                        log.info("Worker finished: %s", outcome)
                    except asyncio.CancelledError:
                        pass
                    except Exception as exc:  # noqa: BLE001
                        log.error("Worker for #%s crashed: %s", app_id, exc, exc_info=True)

                capacity = self.settings.max_concurrent_applications - len(in_flight)
                if capacity > 0 and self._may_start_application():
                    for app in self._next_applications(capacity, exclude=set(in_flight)):
                        in_flight[app.id] = asyncio.create_task(  # type: ignore[index]
                            self._run_application(app.id),  # type: ignore[arg-type]
                            name=f"application-{app.id}",
                        )
                        log_event("APPLICATION_STARTED", application_id=app.id)
                        await asyncio.sleep(
                            self.settings.min_delay_between_applications_seconds
                        )

                await asyncio.sleep(5)

            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the loop must survive
                log.error("Application loop error: %s", exc, exc_info=True)
                await asyncio.sleep(15)

        # Let anything in flight finish its current step.
        if in_flight:
            log.info("Waiting for %d in-flight application(s)", len(in_flight))
            await asyncio.gather(*in_flight.values(), return_exceptions=True)

    # ------------------------------------------------------------------ #
    def _next_applications(self, limit: int, exclude: set[int]) -> List[Any]:
        """Applications ready to be worked on, respecting concurrency."""
        candidates: List[Any] = []
        for state in QUEUEABLE:
            for app in self.db.list_applications(state, limit=50):
                if app.id in exclude:
                    continue
                if app.attempt_count >= self.settings.retry_limit:
                    log.debug("Skipping #%s - retry limit reached", app.id)
                    continue
                candidates.append(app)
                if len(candidates) >= limit:
                    return candidates

        # Applications whose human answer has arrived can resume.
        for app in self.db.list_applications(AppState.WAITING_FOR_USER, limit=50):
            if app.id in exclude or len(candidates) >= limit:
                continue
            # "No pending question" is not the same as "the question was
            # answered". An application parked here that never asked anything
            # would otherwise be resumed on every pass - which is exactly how
            # one job produced eleven identical Telegram messages.
            if not self.db.human_requests(app.id):
                log.debug("#%s is waiting but never asked anything; leaving it", app.id)
                continue
            if not self.db.pending_human_requests(app.id):
                log.info("Application #%s has its answer; resuming", app.id)
                self.db.transition_application(app.id, AppState.APPLYING)  # type: ignore[arg-type]
                candidates.append(self.db.get_application(app.id))  # type: ignore[arg-type]
        return candidates

    def _may_start_application(self) -> bool:
        """Daily cap and inter-application spacing."""
        submitted = self.db.applications_submitted_today()
        if submitted >= self.settings.max_daily_applications:
            log.debug("Daily cap reached (%d)", submitted)
            return False

        recent = self.db.applications_submitted_since(datetime.now() - timedelta(hours=1))
        if recent >= self.settings.max_applications_per_hour:
            log.debug("Hourly rate limit reached (%d)", recent)
            return False
        return True

    # ------------------------------------------------------------------ #
    async def _run_application(self, application_id: int) -> ApplicationOutcome:
        """Run one application inside the concurrency limit."""
        async with self._application_semaphore:
            agent = ApplicationAgent(
                self.db, self.candidate, self.state, self.browser, self.notifier,
                settings=self.settings, claude=self.claude,
            )
            return await agent.apply(application_id)

    # ================================================================== #
    # Reports
    # ================================================================== #
    async def send_daily_summary(self) -> None:
        stats = self.db.daily_summary()
        await self.notifier.send(
            NotificationType.DAILY_SUMMARY, notifications.daily_summary(stats)
        )

    async def send_weekly_summary(self) -> None:
        stats = self.db.stats()
        await self.notifier.send(
            NotificationType.WEEKLY_SUMMARY, notifications.weekly_summary(stats)
        )

    # ================================================================== #
    async def health(self) -> Dict[str, Any]:
        """Component health for ``/health`` and ``scripts/health_check.py``."""
        claude_ok, claude_detail = (
            await asyncio.to_thread(self.claude.health_check)
            if self.claude.available else (False, "no API key")
        )
        telegram_ok, telegram_detail = await self.telegram.health_check()

        return {
            "agent": "running",
            "safety": self.settings.describe_safety(),
            "state": self.state.snapshot(),
            "claude": {"ok": claude_ok, "detail": claude_detail},
            "telegram": {"ok": telegram_ok, "detail": telegram_detail},
            "browser": {"running": self.browser.is_running},
            "database": {"path": str(self.db.path), "ok": True},
            "stats": self.db.stats(),
        }
