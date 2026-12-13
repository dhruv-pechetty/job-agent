"""Time-based triggers.

A small asyncio scheduler rather than a cron dependency: it wakes once a
minute, compares the clock against ``job_search_schedule`` in
``config/settings.json``, and fires each entry at most once per day.

The last-fired date is persisted in ``agent_state``, so a restart does not
re-fire a slot that already ran today, and a slot missed while the process was
down is simply skipped rather than fired late.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from typing import Any, Dict, Optional

from core.config import reload_settings
from core.logging_setup import get_logger, log_event

log = get_logger(__name__)

STATE_KEY = "scheduler_last_fired"

#: Slot name -> what it does. ``daily_summary`` and ``weekly_summary`` are
#: reports; everything else runs a discovery cycle.
DEFAULT_SCHEDULE: Dict[str, str] = {
    "morning": "08:00",
    "midday": "12:00",
    "evening": "18:00",
    "daily_summary": "22:00",
}


class Scheduler:
    """Fires the orchestrator's cycles on a configured daily schedule."""

    def __init__(self, orchestrator: Any, *, tick_seconds: int = 60) -> None:
        self.orchestrator = orchestrator
        self.tick_seconds = tick_seconds
        self._running = False

    # ------------------------------------------------------------------ #
    @property
    def db(self) -> Any:
        return self.orchestrator.db

    def schedule(self) -> Dict[str, str]:
        """Current schedule, re-read each tick so edits apply without a restart."""
        settings = reload_settings()
        return settings.job_search_schedule or DEFAULT_SCHEDULE

    def _last_fired(self) -> Dict[str, str]:
        value = self.db.get_state(STATE_KEY, {})
        return value if isinstance(value, dict) else {}

    def _mark_fired(self, slot: str) -> None:
        fired = self._last_fired()
        fired[slot] = date.today().isoformat()
        self.db.set_state(STATE_KEY, fired)

    # ------------------------------------------------------------------ #
    def due_slots(self, now: Optional[datetime] = None) -> list[str]:
        """Slots whose time has passed today and that have not fired yet."""
        now = now or datetime.now()
        today = now.date().isoformat()
        fired = self._last_fired()
        due: list[str] = []

        for slot, time_string in self.schedule().items():
            if fired.get(slot) == today:
                continue
            try:
                hour, _, minute = str(time_string).partition(":")
                slot_time = now.replace(
                    hour=int(hour), minute=int(minute or 0), second=0, microsecond=0
                )
            except (ValueError, TypeError):
                log.warning("Bad schedule entry %s=%r - skipping", slot, time_string)
                continue

            # Only fire within a window of the slot time, so a process that
            # starts in the evening does not immediately fire the morning slot.
            if slot_time <= now < slot_time + _window():
                due.append(slot)
        return due

    # ------------------------------------------------------------------ #
    async def run(self) -> None:
        """Tick until cancelled."""
        self._running = True
        log.info("Scheduler running. Schedule: %s", self.schedule())

        while self._running:
            try:
                await asyncio.sleep(self.tick_seconds)
                if self.orchestrator.state.stopping:
                    break
                for slot in self.due_slots():
                    await self.fire(slot)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the scheduler must survive
                log.error("Scheduler tick failed: %s", exc, exc_info=True)
                await asyncio.sleep(30)

        log.info("Scheduler stopped")

    def stop(self) -> None:
        self._running = False

    # ------------------------------------------------------------------ #
    async def fire(self, slot: str) -> None:
        """Run one scheduled slot."""
        self._mark_fired(slot)
        log.info("Scheduler firing slot '%s'", slot)
        log_event("SCHEDULER_FIRED", slot)

        try:
            if slot == "daily_summary":
                await self.orchestrator.send_daily_summary()
            elif slot == "weekly_summary":
                await self.orchestrator.send_weekly_summary()
            else:
                # Discovery only runs once the human has authorised it.
                if not self.orchestrator.state.search_started:
                    log.info("Slot '%s' skipped - discovery not authorised yet", slot)
                    return
                if self.orchestrator.state.paused:
                    log.info("Slot '%s' skipped - agent is paused", slot)
                    return
                await self.orchestrator.run_cycle()
        except Exception as exc:  # noqa: BLE001
            log.error("Scheduled slot '%s' failed: %s", slot, exc, exc_info=True)


def _window():
    """How long after its time a slot may still fire."""
    from datetime import timedelta

    return timedelta(minutes=10)
