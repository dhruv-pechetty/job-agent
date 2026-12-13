#!/usr/bin/env python3
"""Interactive login setup.

Opens a real, visible browser using the same persistent profile the agent
uses, so you can sign in to LinkedIn, Handshake, Workday or anything else by
hand. The session is then reused by the agent.

The agent never types credentials and never creates accounts. This script is
the supported way to establish a session - you do the signing in.

    python scripts/setup_login.py                 # open a blank browser
    python scripts/setup_login.py --site linkedin # open a specific site
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import get_settings  # noqa: E402
from core.logging_setup import get_logger, setup_logging  # noqa: E402
from browser.browser_manager import BrowserManager  # noqa: E402

log = get_logger(__name__)

SITES = {
    "linkedin": "https://www.linkedin.com/login",
    "handshake": "https://app.joinhandshake.com/login",
    "indeed": "https://secure.indeed.com/account/login",
    "workday": "https://www.myworkday.com",
    "glassdoor": "https://www.glassdoor.com/profile/login_input.htm",
}


async def main_async(site: str | None) -> int:
    setup_logging()
    settings = get_settings()

    print(
        "\n" + "=" * 62 + "\n"
        "LOGIN SETUP\n" + "=" * 62 + "\n\n"
        f"Opening a browser using the profile at:\n  {settings.browser_profile_dir}\n\n"
        "Sign in to whatever sites you want the agent to use. Your session is\n"
        "stored in that profile directory and reused on later runs.\n\n"
        "The agent will never type your password or create an account.\n"
        "Keep that directory private - it holds live session cookies.\n\n"
        "Press Enter here when you are done.\n"
    )

    # Always visible - the whole point is that you interact with it.
    browser = BrowserManager(headless=False)
    await browser.start()

    page = await browser.new_page()
    url = SITES.get((site or "").lower(), "about:blank")
    if url != "about:blank":
        print(f"Opening {url} ...")
    await page.goto(url)

    if site is None:
        print("Sites you can open in the browser's address bar:")
        for name, target in SITES.items():
            print(f"  {name:<12} {target}")
        print()

    await asyncio.to_thread(input, "Press Enter when you have finished signing in... ")

    # Report what we can see, without touching any credential.
    try:
        cookies = await page.context.cookies()
        domains = sorted({c["domain"].lstrip(".") for c in cookies})
        print(f"\nSession established for {len(domains)} domain(s):")
        for domain in domains[:20]:
            print(f"  - {domain}")
    except Exception as exc:  # noqa: BLE001
        print(f"\nCould not enumerate the session: {exc}")

    await browser.stop()
    print("\nSaved. The agent will reuse this session.\n")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Sign in to job sites manually.")
    parser.add_argument("--site", choices=sorted(SITES), help="Open this site directly.")
    args = parser.parse_args()
    return asyncio.run(main_async(args.site))


if __name__ == "__main__":
    raise SystemExit(main())
