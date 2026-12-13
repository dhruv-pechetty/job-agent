#!/usr/bin/env python3
"""Find your Telegram chat ID.

Give it your bot token, send your bot a message, and it prints the chat ID to
put in .env. This exists because the alternative is hand-parsing a JSON blob
from a curl command.

    python scripts/get_chat_id.py                    # reads TELEGRAM_BOT_TOKEN from .env
    python scripts/get_chat_id.py --token 123:ABC    # or pass it directly
    python scripts/get_chat_id.py --write            # also write it into .env
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import PROJECT_ROOT, _load_dotenv  # noqa: E402

API = "https://api.telegram.org/bot{token}/{method}"


async def main_async(token: str | None, write: bool, wait_seconds: int) -> int:
    import httpx

    if not token:
        _load_dotenv()
        import os

        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()

    if not token:
        print(
            "No bot token.\n\n"
            "Get one first:\n"
            "  1. Open Telegram and search for  @BotFather\n"
            "  2. Send:  /newbot\n"
            "  3. Give it a name, then a username ending in 'bot'\n"
            "  4. It replies with a token like  8123456789:AAHx...\n\n"
            "Then re-run:  python scripts/get_chat_id.py --token <that token>",
            file=sys.stderr,
        )
        return 1

    async with httpx.AsyncClient(timeout=30.0) as client:
        # Confirm the token is real before asking the user to go message it.
        try:
            response = await client.get(API.format(token=token, method="getMe"))
            payload = response.json()
        except Exception as exc:  # noqa: BLE001
            print(f"Could not reach Telegram: {exc}", file=sys.stderr)
            return 1

        if not payload.get("ok"):
            print(
                f"Telegram rejected that token: {payload.get('description')}\n"
                "Check you copied the whole thing, including the digits before the colon.",
                file=sys.stderr,
            )
            return 1

        username = payload["result"].get("username", "your bot")
        print(f"Token is valid. Bot is @{username}.\n")
        print(f"Now open Telegram, go to  @{username}, and send it any message")
        print(f"(just 'hi' is fine). Waiting up to {wait_seconds}s...\n")

        deadline = asyncio.get_event_loop().time() + wait_seconds
        seen: dict[str, str] = {}

        while asyncio.get_event_loop().time() < deadline:
            try:
                response = await client.get(
                    API.format(token=token, method="getUpdates"),
                    params={"timeout": 5, "offset": -10},
                )
                data = response.json()
            except Exception:  # noqa: BLE001 - keep polling through blips
                await asyncio.sleep(2)
                continue

            for update in data.get("result", []):
                message = update.get("message") or update.get("edited_message") or {}
                chat = message.get("chat") or {}
                chat_id = chat.get("id")
                if chat_id is None:
                    continue
                label = chat.get("username") or chat.get("first_name") or chat.get("title") or "?"
                seen[str(chat_id)] = str(label)

            if seen:
                break
            await asyncio.sleep(2)

    if not seen:
        print(
            "No messages arrived.\n\n"
            "Two things usually cause this:\n"
            f"  - You messaged a different bot. It must be @{username}.\n"
            "  - Another process is already polling this token (only one can).\n"
            "    Stop the agent if it is running, then try again.",
            file=sys.stderr,
        )
        return 1

    print("Found:\n")
    for chat_id, label in seen.items():
        print(f"  TELEGRAM_CHAT_ID={chat_id}      (from {label})")

    chat_id = next(iter(seen))
    if write:
        return _write_env(token, chat_id)

    print(
        "\nPut that line in your .env, along with:\n"
        f"  TELEGRAM_BOT_TOKEN={token[:12]}...\n\n"
        "Or re-run with --write and I'll add both for you."
    )
    return 0


def _write_env(token: str, chat_id: str) -> int:
    """Add or update the two Telegram lines in .env, leaving everything else alone."""
    env_path = PROJECT_ROOT / ".env"
    if not env_path.exists():
        example = PROJECT_ROOT / ".env.example"
        env_path.write_text(example.read_text(encoding="utf-8") if example.exists() else "",
                            encoding="utf-8")
        print(f"\nCreated {env_path.name} from the example.")

    text = env_path.read_text(encoding="utf-8")
    for key, value in (("TELEGRAM_BOT_TOKEN", token), ("TELEGRAM_CHAT_ID", chat_id)):
        pattern = rf"^{key}=.*$"
        if re.search(pattern, text, re.MULTILINE):
            text = re.sub(pattern, f"{key}={value}", text, flags=re.MULTILINE)
        else:
            text = text.rstrip("\n") + f"\n{key}={value}\n"
    env_path.write_text(text, encoding="utf-8")

    print(f"\nWrote TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID into {env_path.name}.")

    # Only nag about the key if it is actually missing.
    if not re.search(r"^ANTHROPIC_API_KEY=sk-ant-\S+", text, re.MULTILINE):
        print("Still needed there: ANTHROPIC_API_KEY")
    else:
        print("ANTHROPIC_API_KEY is already set.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Find your Telegram chat ID.")
    parser.add_argument("--token", help="Bot token from @BotFather.")
    parser.add_argument("--write", action="store_true", help="Write both values into .env.")
    parser.add_argument("--wait", type=int, default=90, help="Seconds to wait for your message.")
    args = parser.parse_args()
    try:
        return asyncio.run(main_async(args.token, args.write, args.wait))
    except KeyboardInterrupt:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
