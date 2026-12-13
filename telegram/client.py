"""Minimal async Telegram Bot API client.

Only the handful of methods this project needs: sending messages (with inline
keyboards), answering callback queries, editing messages, sending documents,
and long-polling for updates.

Credentials come from the environment. The token is never logged - the
redaction filter in :mod:`core.logging_setup` masks it if it ever leaks into a
message.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.config import get_settings
from core.errors import APITimeoutError, ConfigurationError
from core.logging_setup import get_logger

log = get_logger(__name__)

API_BASE = "https://api.telegram.org/bot{token}/{method}"

#: Telegram rejects messages above 4096 characters.
MAX_MESSAGE_LENGTH = 4096


@dataclass
class InlineButton:
    """One inline keyboard button."""

    text: str
    callback_data: str

    def to_dict(self) -> Dict[str, str]:
        # Telegram caps callback_data at 64 bytes.
        return {"text": self.text, "callback_data": self.callback_data[:64]}


def keyboard(rows: List[List[InlineButton]]) -> Dict[str, Any]:
    """Build an ``inline_keyboard`` markup payload."""
    return {"inline_keyboard": [[b.to_dict() for b in row] for row in rows]}


class TelegramClient:
    """Async wrapper over the Bot API."""

    def __init__(
        self,
        token: Optional[str] = None,
        chat_id: Optional[str] = None,
        *,
        timeout: float = 30.0,
    ) -> None:
        settings = get_settings()
        self.token = token or settings.telegram_bot_token
        self.chat_id = chat_id or settings.telegram_chat_id
        self.timeout = timeout
        self._client: Any = None
        self._offset: Optional[int] = None

    # ------------------------------------------------------------------ #
    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_id)

    async def _http(self) -> Any:
        if self._client is None:
            import httpx

            self._client = httpx.AsyncClient(timeout=self.timeout)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ------------------------------------------------------------------ #
    async def call(self, method: str, payload: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Any:
        """Invoke one Bot API method and return its ``result``."""
        if not self.token:
            raise ConfigurationError("TELEGRAM_BOT_TOKEN is not set")

        client = await self._http()
        url = API_BASE.format(token=self.token, method=method)
        try:
            response = await client.post(url, json=payload or {}, **kwargs)
        except Exception as exc:  # noqa: BLE001
            raise APITimeoutError(f"Telegram {method} failed: {exc}") from exc

        try:
            data = response.json()
        except Exception as exc:  # noqa: BLE001
            raise APITimeoutError(f"Telegram {method} returned non-JSON: {response.text[:200]}") from exc

        if not data.get("ok"):
            description = data.get("description", "unknown error")
            # 409 means another poller holds the update stream.
            log.error("Telegram %s rejected: %s", method, description)
            raise APITimeoutError(f"Telegram {method}: {description}")
        return data.get("result")

    # ------------------------------------------------------------------ #
    async def health_check(self) -> tuple[bool, str]:
        """Verify the token works and report the bot's username."""
        if not self.token:
            return False, "TELEGRAM_BOT_TOKEN not set"
        if not self.chat_id:
            return False, "TELEGRAM_CHAT_ID not set"
        try:
            me = await self.call("getMe")
            return True, f"@{me.get('username', 'unknown')}"
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)[:120]

    # ------------------------------------------------------------------ #
    async def send(
        self,
        text: str,
        *,
        chat_id: Optional[str] = None,
        buttons: Optional[List[List[InlineButton]]] = None,
        parse_mode: Optional[str] = None,
        silent: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Send a message, splitting it if it exceeds Telegram's length cap."""
        target = chat_id or self.chat_id
        if not target:
            log.warning("No Telegram chat id configured; message dropped: %s", text[:80])
            return None

        chunks = _split_message(text)
        result: Optional[Dict[str, Any]] = None
        for i, chunk in enumerate(chunks):
            payload: Dict[str, Any] = {
                "chat_id": target,
                "text": chunk,
                "disable_notification": silent,
            }
            if parse_mode:
                payload["parse_mode"] = parse_mode
            # Attach the keyboard only to the final chunk.
            if buttons and i == len(chunks) - 1:
                payload["reply_markup"] = keyboard(buttons)
            result = await self.call("sendMessage", payload)
            if len(chunks) > 1:
                await asyncio.sleep(0.3)
        return result

    async def edit_message(
        self, chat_id: str, message_id: int, text: str, *,
        buttons: Optional[List[List[InlineButton]]] = None,
    ) -> Optional[Dict[str, Any]]:
        payload: Dict[str, Any] = {
            "chat_id": chat_id, "message_id": message_id,
            "text": text[:MAX_MESSAGE_LENGTH],
        }
        if buttons is not None:
            payload["reply_markup"] = keyboard(buttons)
        try:
            return await self.call("editMessageText", payload)
        except Exception as exc:  # noqa: BLE001 - editing is cosmetic
            log.debug("Could not edit message %s: %s", message_id, exc)
            return None

    async def answer_callback(self, callback_id: str, text: str = "") -> None:
        """Acknowledge a button press so the client stops showing a spinner."""
        try:
            await self.call(
                "answerCallbackQuery",
                {"callback_query_id": callback_id, "text": text[:200]},
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("answerCallbackQuery failed: %s", exc)

    async def send_document(
        self, path: Path, *, caption: str = "", chat_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Upload a file (used for cover letters and screenshots)."""
        target = chat_id or self.chat_id
        path = Path(path)
        if not target or not path.exists():
            return None
        client = await self._http()
        url = API_BASE.format(token=self.token, method="sendDocument")
        with path.open("rb") as fh:
            files = {"document": (path.name, fh)}
            data = {"chat_id": target, "caption": caption[:1024]}
            try:
                response = await client.post(url, data=data, files=files)
                payload = response.json()
            except Exception as exc:  # noqa: BLE001
                log.warning("sendDocument failed for %s: %s", path.name, exc)
                return None
        if not payload.get("ok"):
            log.warning("sendDocument rejected: %s", payload.get("description"))
            return None
        return payload.get("result")

    # ------------------------------------------------------------------ #
    async def get_updates(self, *, timeout: int = 25) -> List[Dict[str, Any]]:
        """Long-poll for updates, tracking the offset across calls."""
        payload: Dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["message", "callback_query"],
        }
        if self._offset is not None:
            payload["offset"] = self._offset

        updates: List[Dict[str, Any]] = await self.call(
            "getUpdates", payload, timeout=timeout + 15
        ) or []
        if updates:
            self._offset = max(u["update_id"] for u in updates) + 1
        return updates

    async def drop_pending_updates(self) -> None:
        """Skip anything queued while the agent was down.

        Old commands should not execute on startup - the user issued them
        against a state that no longer exists.
        """
        try:
            updates = await self.call("getUpdates", {"timeout": 0, "offset": -1}) or []
            if updates:
                self._offset = updates[-1]["update_id"] + 1
                log.info("Skipped %d update(s) queued while the agent was offline", len(updates))
        except Exception as exc:  # noqa: BLE001
            log.debug("Could not drain pending updates: %s", exc)


def _split_message(text: str, limit: int = MAX_MESSAGE_LENGTH) -> List[str]:
    """Split a long message on line boundaries."""
    if len(text) <= limit:
        return [text]
    chunks: List[str] = []
    current = ""
    for line in text.split("\n"):
        if len(current) + len(line) + 1 > limit:
            if current:
                chunks.append(current)
            # A single line longer than the limit gets hard-split.
            while len(line) > limit:
                chunks.append(line[:limit])
                line = line[limit:]
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    return chunks


_client_singleton: Optional[TelegramClient] = None


def get_telegram() -> TelegramClient:
    """Process-wide Telegram client."""
    global _client_singleton
    if _client_singleton is None:
        _client_singleton = TelegramClient()
    return _client_singleton
