#!/usr/bin/env python3
"""Start the agent.

Boots the orchestrator, the Telegram bot, the scheduler and the health server,
then blocks. Discovery does not begin until you send ``START JOB SEARCH`` in
Telegram - starting this process is not itself authorisation to apply anywhere.

    python scripts/start.py [--no-scheduler] [--no-health-server]
"""

from __future__ import annotations

import argparse
import asyncio
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import get_settings  # noqa: E402
from core.logging_setup import get_logger, log_event, setup_logging  # noqa: E402
from agent.candidate import load_candidate  # noqa: E402
from agent.orchestrator import Orchestrator  # noqa: E402
from observability.server import start_health_server  # noqa: E402

log = get_logger(__name__)


async def main_async(args: argparse.Namespace) -> int:
    setup_logging()
    settings = get_settings()

    candidate = load_candidate()
    missing = candidate.missing_fields()
    if missing and not args.force:
        print(
            "Refusing to start: your candidate profile is incomplete.\n\n"
            "Missing:\n" + "\n".join(f"  - {m}" for m in missing) + "\n\n"
            "Run 'python scripts/initialize.py' for the full report, fill in\n"
            "candidate/*.json, and try again. Use --force to start anyway (the\n"
            "agent will just ask you about every gap over Telegram).",
            file=sys.stderr,
        )
        return 2

    orchestrator = Orchestrator(candidate=candidate, settings=settings)

    loop = asyncio.get_running_loop()

    health_server = None
    if not args.no_health_server:
        # The health server runs on its own thread, so it hops back onto this
        # loop to build a snapshot.
        def snapshot() -> dict:
            return asyncio.run_coroutine_threadsafe(
                orchestrator.health(), loop
            ).result(timeout=20)

        health_server = start_health_server(snapshot, port=settings.health_port)

    def _request_stop(signame: str) -> None:
        log.info("Received %s - shutting down", signame)
        orchestrator.state.request_stop()
        orchestrator.request_shutdown()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_stop, sig.name)
        except NotImplementedError:  # pragma: no cover - Windows
            pass

    log.info("=" * 60)
    log.info("JOB AGENT STARTING")
    log.info(settings.describe_safety())
    log.info("=" * 60)
    log_event("AGENT_STARTED", settings.describe_safety())

    try:
        await orchestrator.start(run_scheduler=not args.no_scheduler)
    finally:
        if health_server is not None:
            health_server.shutdown()
        log_event("AGENT_STOPPED")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the job application agent.")
    parser.add_argument("--no-scheduler", action="store_true",
                        help="Do not run scheduled searches.")
    parser.add_argument("--no-health-server", action="store_true",
                        help="Do not expose /health /status /logs.")
    parser.add_argument("--force", action="store_true",
                        help="Start even with an incomplete candidate profile.")
    args = parser.parse_args()
    try:
        return asyncio.run(main_async(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
