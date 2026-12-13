#!/usr/bin/env python3
"""One-shot health check.

Queries a running agent's ``/health`` endpoint if it is up; otherwise checks
each component directly. Exit code 0 = healthy, 1 = degraded, 2 = broken -
suitable for a Docker HEALTHCHECK or a cron alert.

    python scripts/health_check.py [--json] [--port 8787]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import get_settings  # noqa: E402
from core.logging_setup import setup_logging  # noqa: E402
from agent.claude_client import get_claude  # noqa: E402
from database.database import get_db  # noqa: E402
from telegram.client import get_telegram  # noqa: E402


async def probe_running_agent(port: int) -> dict | None:
    """Ask a live agent for its health, if one is listening."""
    try:
        import httpx

        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(f"http://127.0.0.1:{port}/health")
            if response.status_code == 200:
                return response.json()
    except Exception:  # noqa: BLE001 - not running is a normal outcome
        return None
    return None


async def direct_check() -> dict:
    """Check each component without a running agent."""
    settings = get_settings()
    result: dict = {"source": "direct", "components": {}}

    try:
        db = get_db()
        stats = db.stats()
        result["components"]["database"] = True
        result["stats"] = stats
    except Exception as exc:  # noqa: BLE001
        result["components"]["database"] = False
        result["database_error"] = str(exc)
        result["stats"] = {}

    claude = get_claude()
    if claude.available:
        ok, detail = await asyncio.to_thread(claude.health_check)
    else:
        ok, detail = False, "ANTHROPIC_API_KEY not set"
    result["components"]["claude"] = ok
    result["claude_detail"] = detail

    telegram = get_telegram()
    ok, detail = await telegram.health_check()
    await telegram.close()
    result["components"]["telegram"] = ok
    result["telegram_detail"] = detail

    result["safety"] = settings.describe_safety()
    result["status"] = "healthy" if all(result["components"].values()) else "degraded"
    return result


async def main_async(args: argparse.Namespace) -> int:
    setup_logging("WARNING")
    settings = get_settings()

    payload = await probe_running_agent(args.port or settings.health_port)
    live = payload is not None
    if payload is None:
        payload = await direct_check()
    payload["agent_process_running"] = live

    if args.json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(f"Agent process:  {'RUNNING' if live else 'not running'}")
        print(f"Overall:        {payload.get('status', 'unknown').upper()}")
        for name, ok in (payload.get("components") or {}).items():
            print(f"  {name:<12} {'OK' if ok else 'FAIL'}")
        if payload.get("safety"):
            print(f"\n{payload['safety']}")
        stats = payload.get("stats") or {}
        if stats:
            print(
                f"\nJobs: {stats.get('jobs_discovered', 0)}   "
                f"Applications: {stats.get('applications_total', 0)}   "
                f"Submitted: {stats.get('applications_submitted', 0)}"
            )
            waiting = int(stats.get("applications_waiting_user", 0)) + int(
                stats.get("applications_awaiting_approval", 0)
            )
            if waiting:
                print(f"Waiting on you: {waiting}")
        if payload.get("stuck"):
            print(f"Stuck applications: {payload['stuck']}")

    status = payload.get("status", "degraded")
    if status == "healthy":
        return 0
    return 1 if any((payload.get("components") or {}).values()) else 2


def main() -> int:
    parser = argparse.ArgumentParser(description="Check agent health.")
    parser.add_argument("--json", action="store_true", help="Machine-readable output.")
    parser.add_argument("--port", type=int, default=None, help="Health server port.")
    args = parser.parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
