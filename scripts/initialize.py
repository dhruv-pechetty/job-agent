#!/usr/bin/env python3
"""Initialization mode.

Validates everything and reports what is missing. Deliberately inert: it does
not search, does not apply, and does not submit. Run this first, and after any
change to your candidate data.

    python scripts/initialize.py [--skip-browser] [--reingest]
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import List

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import (  # noqa: E402
    PROJECT_ROOT, RESUME_DIR, ensure_directories, get_settings,
)
from core.logging_setup import get_logger, setup_logging  # noqa: E402
from agent.candidate import load_candidate  # noqa: E402
from agent.claude_client import get_claude  # noqa: E402
from agent.resume_ingest import ingest_all  # noqa: E402
from database.database import get_db  # noqa: E402
from telegram.client import get_telegram  # noqa: E402

log = get_logger(__name__)

OK = "READY"
MISSING = "MISSING"


def _line(label: str, value: str, detail: str = "") -> str:
    return f"  {label:<22} {value}" + (f"   ({detail})" if detail else "")


async def run(skip_browser: bool = False, reingest: bool = False) -> int:
    """Validate every component. Returns a shell exit code."""
    setup_logging()
    ensure_directories()
    settings = get_settings()

    report: List[str] = ["", "=" * 62, "JOB AGENT INITIALIZATION", "=" * 62, ""]
    problems: List[str] = []
    todo: List[str] = []

    # ---- environment --------------------------------------------------
    env_path = PROJECT_ROOT / ".env"
    if not env_path.exists():
        problems.append(".env does not exist")
        todo.append("Copy .env.example to .env and fill in your credentials.")
    report.append(_line("Environment file:", OK if env_path.exists() else MISSING, str(env_path.name)))

    # ---- database -----------------------------------------------------
    try:
        db = get_db()
        stats = db.stats()
        report.append(_line("Database:", OK, f"{db.path.name}, {stats['jobs_discovered']} jobs tracked"))
    except Exception as exc:  # noqa: BLE001
        report.append(_line("Database:", MISSING, str(exc)[:60]))
        problems.append(f"Database: {exc}")
        return _finish(report, problems, todo, 1)

    # ---- candidate profile --------------------------------------------
    candidate = load_candidate()
    missing_fields = candidate.missing_fields()
    if missing_fields:
        report.append(_line("Candidate profile:", MISSING, f"{len(missing_fields)} field(s) empty"))
        problems.append(f"{len(missing_fields)} candidate fields are UNKNOWN")
        todo.append(
            "Fill these in candidate/*.json:\n"
            + "\n".join(f"      - {f}" for f in missing_fields)
        )
    else:
        report.append(_line("Candidate profile:", "LOADED", candidate.full_name or ""))

    # Work authorization gets its own line - it gates everything.
    if candidate.work_authorization_known:
        report.append(_line("Work authorization:", "VERIFIED"))
    else:
        report.append(_line("Work authorization:", MISSING, "required before applying"))

    # ---- resumes -------------------------------------------------------
    resume_files = [
        p for p in RESUME_DIR.glob("*")
        if p.is_file() and p.suffix.lower() in {".pdf", ".docx", ".txt", ".md"}
        and not p.name.startswith(".")
    ]
    if not resume_files:
        report.append(_line("Resumes:", MISSING, f"none in {RESUME_DIR.relative_to(PROJECT_ROOT)}/"))
        problems.append("No resumes found")
        todo.append(f"Put your resume PDFs in {RESUME_DIR.relative_to(PROJECT_ROOT)}/")
    else:
        try:
            stored = ingest_all(db, use_claude=get_claude().available, force=reingest)
            report.append(_line("Resumes:", f"{len(stored)} loaded",
                                ", ".join(r.name for r in stored[:4])))
            for resume in stored:
                report.append(f"      - {resume.name:<34} category={resume.category or '?'}"
                              f"  skills={len(resume.skills)}")
        except Exception as exc:  # noqa: BLE001
            report.append(_line("Resumes:", MISSING, str(exc)[:60]))
            problems.append(f"Resume ingestion: {exc}")

    # ---- verified answers ----------------------------------------------
    # candidate/verified_answers.json is the file you edit; the database is what
    # the question engine reads. Sync the file in so both agree.
    imported, conflicts = _sync_verified_answers(db, candidate)
    if conflicts:
        problems.append(f"{len(conflicts)} conflicting verified answer(s)")
        todo.append(
            "Resolve these conflicts between candidate/verified_answers.json"
            " and the stored answers - I will not pick one for you:\n"
            + "\n".join(f"      - {c}" for c in conflicts)
        )
    answers = db.list_candidate_answers()
    detail = f"{len(answers)} stored"
    if imported:
        detail += f", {imported} imported from verified_answers.json"
    report.append(_line("Verified answers:", detail))
    if len(answers) < 3:
        todo.append(
            "Add answers to common application questions with:\n"
            "      python scripts/add_answer.py \"question\" \"answer\""
        )

    # ---- Claude ---------------------------------------------------------
    claude = get_claude()
    if not claude.available:
        report.append(_line("Claude:", "NOT CONNECTED", "ANTHROPIC_API_KEY not set"))
        problems.append("Claude API key missing")
        todo.append("Set ANTHROPIC_API_KEY in .env")
    else:
        ok, detail = await asyncio.to_thread(claude.health_check)
        report.append(_line("Claude:", "CONNECTED" if ok else "NOT CONNECTED",
                            f"{settings.claude_model}" if ok else detail))
        if not ok:
            problems.append(f"Claude: {detail}")

    # ---- Telegram --------------------------------------------------------
    telegram = get_telegram()
    if not telegram.configured:
        report.append(_line("Telegram:", "NOT CONNECTED", "token or chat id missing"))
        problems.append("Telegram not configured")
        todo.append(
            "Create a bot with @BotFather, then set TELEGRAM_BOT_TOKEN and\n"
            "      TELEGRAM_CHAT_ID in .env (get your chat id from @userinfobot)."
        )
    else:
        ok, detail = await telegram.health_check()
        report.append(_line("Telegram:", "CONNECTED" if ok else "NOT CONNECTED", detail))
        if not ok:
            problems.append(f"Telegram: {detail}")
        await telegram.close()

    # ---- Playwright -------------------------------------------------------
    if skip_browser:
        report.append(_line("Playwright:", "SKIPPED", "--skip-browser"))
    else:
        from browser.browser_manager import BrowserManager

        browser = BrowserManager(headless=True)
        ok, detail = await browser.health_check()
        await browser.stop()
        report.append(_line("Playwright:", OK if ok else "NOT READY", detail[:60]))
        if not ok:
            problems.append(f"Playwright: {detail}")
            todo.append("Run: playwright install chromium")

    # ---- configuration -----------------------------------------------------
    report += [
        "",
        "-" * 62,
        "CONFIGURATION",
        "-" * 62,
        _line("Match threshold:", f"{settings.min_match_score}%"),
        _line("Test mode:", str(settings.test_mode).upper()),
        _line("Auto submit:", str(settings.auto_submit).upper()),
        _line("Require approval:", str(settings.require_approval).upper()),
        _line("Daily cap:", str(settings.max_daily_applications)),
        _line("Max concurrent:", str(settings.max_concurrent_applications)),
        _line("Target roles:", f"{len(settings.target_roles)} configured"),
        "",
        f"  {settings.describe_safety()}",
    ]

    return _finish(report, problems, todo, 0 if not problems else 2)


def _sync_verified_answers(db, candidate) -> tuple[int, List[str]]:
    """Import candidate/verified_answers.json into the database.

    Returns ``(imported_count, conflicts)``. A conflict means the file and the
    database disagree about the same question; we report it and change nothing,
    because picking one silently is exactly how a wrong answer gets submitted.
    """
    from agent.question_engine import classify

    entries = candidate.verified_answers.get("answers", []) or []
    imported = 0
    conflicts: List[str] = []

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        question = str(entry.get("question", "")).strip()
        answer = str(entry.get("answer", "")).strip()
        if not question or not answer or answer.upper() == "UNKNOWN":
            continue
        category, sensitive = classify(question)
        try:
            db.add_candidate_answer(
                question, answer,
                category=entry.get("category") or category,
                source=entry.get("source", "file"),
                is_sensitive=bool(entry.get("is_sensitive", sensitive)),
            )
            imported += 1
        except ValueError as exc:
            conflicts.append(str(exc).split(". Resolve")[0])

    return imported, conflicts


def _finish(report: List[str], problems: List[str], todo: List[str], code: int) -> int:
    report += ["", "=" * 62]
    if problems:
        report += ["", f"NOT READY - {len(problems)} item(s) need attention:", ""]
        report += [f"  {i}. {p}" for i, p in enumerate(problems, 1)]
        if todo:
            report += ["", "WHAT TO DO:", ""]
            report += [f"  {i}. {t}" for i, t in enumerate(todo, 1)]
    else:
        report += [
            "",
            "JOB AGENT INITIALIZED.",
            "",
            "Nothing has been searched, applied to, or submitted.",
            "",
            "When you are ready, start the agent:",
            "    python scripts/start.py",
            "",
            "then send this in Telegram to authorise discovery:",
            "    START JOB SEARCH",
        ]
    report.append("")
    print("\n".join(report))
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate the job agent setup.")
    parser.add_argument("--skip-browser", action="store_true",
                        help="Skip the Playwright check (faster).")
    parser.add_argument("--reingest", action="store_true",
                        help="Re-read every resume even if unchanged.")
    parser.add_argument("--quiet", action="store_true",
                        help="Print nothing; use the exit code only. For scripts.")
    args = parser.parse_args()

    if args.quiet:
        # Suppress both the report and the logging the checks emit, so a caller
        # can branch on the exit code alone.
        import contextlib, io, logging
        logging.disable(logging.CRITICAL)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            return asyncio.run(run(skip_browser=args.skip_browser, reingest=args.reingest))

    return asyncio.run(run(skip_browser=args.skip_browser, reingest=args.reingest))


if __name__ == "__main__":
    raise SystemExit(main())
