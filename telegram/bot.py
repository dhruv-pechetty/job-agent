"""Telegram polling loop and dispatcher.

Runs as one long-lived asyncio task alongside the application workers. It:

* long-polls ``getUpdates``,
* rejects anything not from the configured chat,
* routes slash commands to :mod:`telegram.handlers`,
* routes inline-button presses to the approval flow,
* routes bare replies to the question they answer,
* recognises the literal ``START JOB SEARCH`` authorisation phrase.

A bare reply is matched to a question by looking for ``QUESTION_ID: Q-...`` in
the message being replied to. If the user just sends a message with no reply
context and exactly one question is open, it answers that one; if several are
open it asks which, rather than guessing.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Callable, Dict, List, Optional

from core.logging_setup import get_logger
from agent.state_manager import ApprovalDecision, StateManager
from database.database import Database
from telegram import handlers
from telegram.client import TelegramClient

log = get_logger(__name__)

#: The literal phrase that authorises discovery to begin.
START_PHRASE = "START JOB SEARCH"

QUESTION_ID_RE = re.compile(r"QUESTION_ID:\s*(Q-\d{4}-\d+)", re.IGNORECASE)
APPLICATION_ID_RE = re.compile(r"APPLICATION:\s*#?(\d+)", re.IGNORECASE)


class TelegramBot:
    """Long-polling dispatcher."""

    def __init__(
        self,
        client: TelegramClient,
        db: Database,
        state: StateManager,
        *,
        on_start_search: Optional[Callable[[], Any]] = None,
        on_manual_search: Optional[Callable[[List[str]], Any]] = None,
    ) -> None:
        self.client = client
        self.db = db
        self.state = state
        self.on_start_search = on_start_search
        self.on_manual_search = on_manual_search
        self._running = False

    # ------------------------------------------------------------------ #
    async def run(self) -> None:
        """Poll until stopped."""
        if not self.client.configured:
            log.warning("Telegram is not configured; the bot loop will not start")
            return

        ok, detail = await self.client.health_check()
        if not ok:
            log.error("Telegram health check failed: %s", detail)
            return
        log.info("Telegram bot connected as %s", detail)

        # Commands queued while we were down refer to a state that no longer
        # exists, so discard them rather than replaying them.
        await self.client.drop_pending_updates()

        self._running = True
        consecutive_errors = 0

        while self._running and not self.state.stopping:
            try:
                updates = await self.client.get_updates(timeout=25)
                consecutive_errors = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep polling through blips
                consecutive_errors += 1
                backoff = min(60, 2 ** consecutive_errors)
                log.warning(
                    "getUpdates failed (%s); retrying in %ss", type(exc).__name__, backoff
                )
                await asyncio.sleep(backoff)
                continue

            if updates:
                # Without this there is no way to tell "the command was not
                # received" from "the command was received and did nothing".
                log.info("Received %d update(s) from Telegram", len(updates))

            for update in updates:
                try:
                    await self.dispatch(update)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - one bad update must not kill the loop
                    log.error("Error handling update: %s", exc, exc_info=True)

        log.info("Telegram bot loop stopped")

    def stop(self) -> None:
        self._running = False

    # ------------------------------------------------------------------ #
    async def dispatch(self, update: Dict[str, Any]) -> None:
        """Route one update."""
        if "callback_query" in update:
            await self._handle_callback(update["callback_query"])
            return
        message = update.get("message")
        if message:
            await self._handle_message(message)

    # ------------------------------------------------------------------ #
    def _authorized(self, chat_id: Any) -> bool:
        """Only the configured chat may command this bot."""
        expected = str(self.client.chat_id or "").strip()
        return bool(expected) and str(chat_id).strip() == expected

    # ------------------------------------------------------------------ #
    async def _handle_message(self, message: Dict[str, Any]) -> None:
        chat_id = str(message.get("chat", {}).get("id", ""))
        text = (message.get("text") or "").strip()
        if not text:
            return

        if not self._authorized(chat_id):
            log.warning("Ignoring message from unauthorized chat %s", chat_id)
            return

        reply_source = (message.get("reply_to_message") or {}).get("text", "")

        # 1. The authorisation phrase.
        if text.strip().upper() == START_PHRASE:
            await self._handle_start_search()
            return

        # 2. Slash commands.
        command, args = handlers.parse_command(text)
        if command:
            await self._run_command(command, args, text, chat_id, reply_source)
            return

        # 3. A bare reply to a question message.
        await self._handle_bare_answer(text, reply_source)

    # ------------------------------------------------------------------ #
    async def _run_command(
        self, command: str, args: List[str], raw: str, chat_id: str, reply_source: str
    ) -> None:
        ctx = handlers.CommandContext(
            db=self.db, state=self.state, args=args, raw_text=raw,
            chat_id=chat_id, reply_to_text=reply_source,
        )

        log.info("Command /%s from chat %s (args=%r)", command, chat_id, args)

        if command == "search":
            await self._handle_search(args)
            return

        handler = handlers.SYNC_COMMANDS.get(command)
        if handler is not None:
            text, buttons = handler(ctx)
            await self.client.send(text, buttons=buttons)
            return

        async_handler = handlers.ASYNC_COMMANDS.get(command)
        if async_handler is not None:
            text, buttons = await async_handler(ctx)
            await self.client.send(text, buttons=buttons)
            return

        await self.client.send(
            f"Unknown command: /{command}\nSend /help for the command list."
        )

    # ------------------------------------------------------------------ #
    async def _handle_start_search(self) -> None:
        if self.state.search_started:
            await self.client.send(
                "Job search is already authorised.\n"
                "/pause to stop starting new applications, /status for counts."
            )
            return
        self.state.mark_search_started()
        self.state.resume()
        await self.client.send(
            "Job search authorised.\n\n"
            "I will discover jobs, score them against your verified profile, and "
            "prepare applications.\n"
            "Nothing gets submitted without your approval.\n\n"
            "/status for progress, /pause to hold."
        )
        if self.on_start_search is not None:
            result = self.on_start_search()
            if asyncio.iscoroutine(result):
                asyncio.create_task(result)

    async def _handle_search(self, args: List[str]) -> None:
        if self.on_manual_search is None:
            log.error("/search received but on_manual_search is not wired")
            await self.client.send("Search is not wired up in this process.")
            return
        terms = args or []
        await self.client.send(
            f"Starting a search{' for: ' + ' '.join(terms) if terms else ''}.\n"
            "I'll report what I find."
        )
        result = self.on_manual_search(terms)
        if asyncio.iscoroutine(result):
            asyncio.create_task(result)

    # ------------------------------------------------------------------ #
    async def _handle_bare_answer(self, text: str, reply_source: str) -> None:
        """Route a plain message to the question it is answering."""
        uid: Optional[str] = None

        # Prefer the id embedded in the message being replied to.
        match = QUESTION_ID_RE.search(reply_source or "")
        if match:
            uid = match.group(1).upper()

        pending = self.state.pending_questions()
        if uid is None:
            if not pending:
                await self.client.send(
                    "I'm not waiting on an answer right now.\n"
                    "Send /help for what I can do, or /pending to see anything outstanding."
                )
                return
            if len(pending) > 1:
                # Never guess which question a vague reply belongs to.
                listing = "\n".join(
                    f"  {r.request_uid}  {r.question[:70]}" for r in pending[:6]
                )
                await self.client.send(
                    "I have more than one question open, so I don't want to guess "
                    "which one this answers.\n\n"
                    f"{listing}\n\n"
                    "Reply with:  /answer <QUESTION_ID> <your answer>"
                )
                return
            uid = pending[0].request_uid

        ctx = handlers.CommandContext(
            db=self.db, state=self.state, args=[uid, *text.split()],
            raw_text=text, chat_id=str(self.client.chat_id),
        )
        reply_text, buttons = await handlers.handle_answer(ctx)
        await self.client.send(reply_text, buttons=buttons)

    # ------------------------------------------------------------------ #
    async def _handle_callback(self, callback: Dict[str, Any]) -> None:
        """Handle an inline-button press."""
        callback_id = callback.get("id", "")
        data = callback.get("data", "") or ""
        chat_id = str(callback.get("message", {}).get("chat", {}).get("id", ""))

        if not self._authorized(chat_id):
            await self.client.answer_callback(callback_id, "Not authorized")
            return

        action, _, raw_id = data.partition(":")
        try:
            app_id = int(raw_id)
        except ValueError:
            await self.client.answer_callback(callback_id, "Malformed request")
            return

        if action == "approve":
            from core.config import get_settings

            if get_settings().test_mode:
                await self.client.answer_callback(callback_id, "TEST_MODE - not submitting")
                await self.client.send(
                    f"TEST_MODE is on, so I did not submit #{app_id}.\n"
                    "Set TEST_MODE=false in .env to allow real submissions."
                )
                return
            ok = await self.state.deliver_decision(app_id, ApprovalDecision.APPROVE)
            await self.client.answer_callback(
                callback_id, "Approved - submitting" if ok else "No longer awaiting approval"
            )
            if ok:
                await self.client.send(f"Approved #{app_id}. Submitting now.")

        elif action == "skip":
            ok = await self.state.deliver_decision(app_id, ApprovalDecision.SKIP)
            await self.client.answer_callback(
                callback_id, "Skipped" if ok else "No longer awaiting approval"
            )
            if ok:
                await self.client.send(f"Skipped #{app_id}. It will not be submitted.")

        elif action == "review":
            await self.client.answer_callback(callback_id, "Sending details")
            await self.client.send(self._review_text(app_id))

        else:
            await self.client.answer_callback(callback_id, "Unknown action")

    # ------------------------------------------------------------------ #
    def _review_text(self, app_id: int) -> str:
        """Full detail for the REVIEW button: every field we are about to send."""
        app = self.db.get_application(app_id)
        if app is None:
            return f"No application #{app_id}."
        job = self.db.get_job(app.job_id)
        resume = self.db.get_resume(app.resume_id) if app.resume_id else None
        score = self.db.get_score(app.job_id)

        lines = [
            f"APPLICATION #{app_id} - FULL REVIEW",
            "",
            f"Company:  {job.company if job else '?'}",
            f"Position: {job.title if job else '?'}",
            f"URL:      {job.best_url if job else '?'}",
            f"Resume:   {resume.name if resume else 'none selected'}",
            f"Status:   {app.status}",
            "",
        ]
        if score:
            lines += [
                f"Match: {score.match_score:.1f}% ({score.label})",
                f"  technical {score.technical_score}  experience {score.experience_score}"
                f"  role {score.role_score}  education {score.education_score}",
                f"  projects {score.project_score}  location {score.location_score}"
                f"  authorization {score.authorization_score}  other {score.other_score}",
                "",
            ]
            if score.unknown_list:
                lines += ["Unknowns:", *[f"  - {u}" for u in score.unknown_list[:6]], ""]

        filled = app.filled_fields
        if filled:
            lines.append("Values I filled in:")
            for key, value in list(filled.items())[:25]:
                shown = str(value)
                if len(shown) > 90:
                    shown = shown[:87] + "..."
                lines.append(f"  {key}: {shown}")
            lines.append("")

        questions = self.db.list_questions(app_id)
        if questions:
            lines.append("Questions answered:")
            for q in questions[:15]:
                lines.append(f"  Q: {q.question[:90]}")
                lines.append(f"  A: {str(q.answer)[:90]}  [{q.answer_source}]")
            lines.append("")

        letter = self.db.get_cover_letter(app.cover_letter_id) if app.cover_letter_id else None
        if letter:
            lines += ["Cover letter (first 600 chars):", letter.body[:600], ""]

        lines += [f"/approve {app_id}   to submit", f"/reject {app_id}    to skip"]
        return "\n".join(lines)
