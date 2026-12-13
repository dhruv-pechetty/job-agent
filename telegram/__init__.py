"""Telegram control interface.

Implemented directly against the Bot API over HTTPS rather than through an SDK,
so this package name does not collide with a third-party ``telegram`` module
and the dependency surface stays small.
"""

from telegram.client import TelegramClient, get_telegram  # noqa: F401

__all__ = ["TelegramClient", "get_telegram"]
