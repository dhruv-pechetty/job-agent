#!/usr/bin/env python3
"""Application tracking dashboard.

A read-only view of what the agent has done. Refreshes in place with --watch.

    python scripts/dashboard.py
    python scripts/dashboard.py --watch
    python scripts/dashboard.py --applications 30
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, List

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import get_settings  # noqa: E402
from core.logging_setup import setup_logging  # noqa: E402
from database.database import get_db  # noqa: E402


def build(db: Any, application_limit: int = 20) -> str:
    settings = get_settings()
    stats = db.stats()
    lines: List[str] = []

    def rule(title: str = "") -> None:
        lines.append(f"── {title} " + "─" * max(0, 68 - len(title)) if title else "─" * 72)

    lines.append("")
    rule("JOB AGENT DASHBOARD")
    lines.append(f"  {settings.describe_safety()}")
    lines.append(f"  Threshold {settings.min_match_score}%   "
                 f"Daily cap {settings.max_daily_applications}   "
                 f"Concurrency {settings.max_concurrent_applications}")
    lines.append("")

    rule("PIPELINE")
    lines.append(f"  Jobs discovered   {stats['jobs_discovered']:>6}")
    lines.append(f"  Jobs analyzed     {stats['jobs_analyzed']:>6}")
    lines.append(f"  Jobs qualified    {stats['jobs_qualified']:>6}")
    lines.append(f"  Jobs skipped      {stats['jobs_skipped']:>6}")
    lines.append("")

    rule("APPLICATIONS")
    lines.append(f"  Submitted         {stats['applications_submitted']:>6}"
                 f"   ({stats['applications_submitted_today']} today)")
    lines.append(f"  In progress       {stats['applications_applying']:>6}")
    lines.append(f"  Waiting on you    {stats['applications_waiting_user']:>6}")
    lines.append(f"  Awaiting approval {stats['applications_awaiting_approval']:>6}")
    lines.append(f"  Needs review      {stats['needs_review']:>6}")
    lines.append(f"  CAPTCHA blocked   {stats['captcha_blocked']:>6}")
    lines.append(f"  Failed            {stats['applications_failed']:>6}")
    lines.append(f"  Open questions    {stats['pending_questions']:>6}")
    lines.append("")

    avg = stats.get("average_match_score")
    rule("QUALITY")
    lines.append(f"  Average match score  {avg:.1f}%" if avg else "  Average match score  -")
    lines.append(f"  Resumes loaded       {stats['resumes']}")
    lines.append(f"  Verified answers     {stats['verified_answers']}")
    lines.append(f"  Errors (24h)         {stats['errors_24h']}")
    lines.append("")

    # --- top companies and roles -------------------------------------
    apps = db.list_applications(limit=500)
    jobs = [db.get_job(a.job_id) for a in apps]
    jobs = [j for j in jobs if j]
    if jobs:
        rule("TOP COMPANIES APPLIED TO")
        for company, count in Counter(j.company for j in jobs).most_common(5):
            lines.append(f"  {count:>3}x  {company}")
        lines.append("")
        rule("TOP ROLES")
        for title, count in Counter(j.title for j in jobs).most_common(5):
            lines.append(f"  {count:>3}x  {title}")
        lines.append("")

    # --- best matches --------------------------------------------------
    top = [j for j in db.top_jobs(limit=8) if j.match_score is not None]
    if top:
        rule("BEST MATCHES")
        for job in top:
            lines.append(f"  {job.match_score:5.1f}%  {job.title[:44]:46} {job.company[:20]}")
        lines.append("")

    # --- recent applications -------------------------------------------
    recent = db.list_applications(limit=application_limit)
    if recent:
        rule(f"RECENT APPLICATIONS ({len(recent)})")
        lines.append(f"  {'ID':<5} {'STATE':<20} {'MATCH':<7} JOB")
        for app in recent:
            job = db.get_job(app.job_id)
            score = f"{job.match_score:.0f}%" if job and job.match_score is not None else "-"
            label = job.summary()[:44] if job else f"job #{app.job_id}"
            lines.append(f"  #{app.id:<4} {app.status:<20} {score:<7} {label}")
        lines.append("")

    # --- what needs you -------------------------------------------------
    pending = db.pending_human_requests()
    if pending:
        rule("WAITING FOR YOU")
        for req in pending[:8]:
            lines.append(f"  {req.request_uid}  {req.question[:56]}")
            lines.append(f"           -> /answer {req.request_uid} <answer>")
        lines.append("")

    rule()
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Job agent dashboard.")
    parser.add_argument("--watch", action="store_true", help="Refresh every 10 seconds.")
    parser.add_argument("--interval", type=int, default=10, help="Refresh interval.")
    parser.add_argument("--applications", type=int, default=20, help="How many to list.")
    args = parser.parse_args()

    setup_logging("WARNING")
    db = get_db()

    if not args.watch:
        print(build(db, args.applications))
        return 0

    try:
        while True:
            print("\033[2J\033[H", end="")  # clear + home
            print(build(db, args.applications))
            print(f"  refreshing every {args.interval}s - Ctrl-C to exit")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
