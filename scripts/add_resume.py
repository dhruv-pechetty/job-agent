#!/usr/bin/env python3
"""Add resumes and ingest them.

    python scripts/add_resume.py ~/Downloads/My_Resume.pdf
    python scripts/add_resume.py ~/Downloads/*.pdf
    python scripts/add_resume.py --reingest          # re-read what is already there

Copies each file into ``candidate/resumes/``, extracts its text, categorises it
and stores metadata so the selector can choose between them per job.
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.resume_ingest import ingest_all  # noqa: E402
from core.config import PROJECT_ROOT  # noqa: E402
from database.database import get_db  # noqa: E402

RESUME_DIR = PROJECT_ROOT / "candidate" / "resumes"
SUPPORTED = {".pdf", ".docx", ".txt", ".md"}

#: Filenames that are obviously not resumes. A wildcard like ``~/Downloads/*.pdf``
#: sweeps in bank statements, passport scans and immigration paperwork; those
#: must never reach the resume pool, where their text would be extracted, sent
#: to the model, and potentially quoted into a job application.
NEVER_A_RESUME = re.compile(
    r"passport|acct[ _-]?statement|bank[ _-]?statement|account[ _-]?statement|"
    r"addendum|rental|lease|tenanc|mortgage|\bw-?2\b|\b1099\b|tax[ _-]?return|"
    r"\bssn\b|social[ _-]?security|driver.?s?[ _-]?licen|\bi-?20\b|\bi-?94\b|"
    r"\bead\b|green[ _-]?card|visa[ _-]?(stamp|page)|birth[ _-]?certificate|"
    r"medical|insurance[ _-]?card|invoice|receipt|adobe[ _-]?scan|"
    r"assignment|homework|\bhw[0-9]|exam|quiz|syllabus|lecture|session[ _-]?[0-9]",
    re.IGNORECASE,
)

#: Above this many files at once, the caller almost certainly used a wildcard
#: over a whole directory rather than naming their resumes.
BULK_THRESHOLD = 8


def _looks_like_a_resume(path: Path) -> tuple[bool, str]:
    """Cheap filename screen. Not clever - just refuses the obvious disasters."""
    if NEVER_A_RESUME.search(path.name):
        return False, "filename suggests a personal or course document, not a resume"
    return True, ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Add and ingest resumes.")
    parser.add_argument("files", nargs="*", type=Path, help="Resume files to add.")
    parser.add_argument("--reingest", action="store_true",
                        help="Re-read resumes already in candidate/resumes/.")
    parser.add_argument("--no-claude", action="store_true",
                        help="Keyword extraction only; skip the Claude enrichment.")
    parser.add_argument("--force", action="store_true",
                        help="Override the bulk and non-resume guards. Think first.")
    args = parser.parse_args()

    RESUME_DIR.mkdir(parents=True, exist_ok=True)

    candidates = [f.expanduser() for f in args.files]

    # A wildcard over Downloads is the failure mode this guard exists for.
    if len(candidates) > BULK_THRESHOLD and not args.force:
        print(
            f"Refusing to add {len(candidates)} files at once.\n\n"
            "That many usually means a wildcard over a whole folder, which sweeps in\n"
            "bank statements, passport scans and coursework. Their text would be\n"
            "extracted into the database and sent to the model.\n\n"
            "Name your resumes explicitly:\n"
            "  python scripts/add_resume.py ~/Downloads/My_Resume.pdf\n\n"
            f"If you really mean all {len(candidates)}, re-run with --force.",
            file=sys.stderr,
        )
        return 1

    for src in candidates:
        if not src.is_file():
            print(f"  skipped (not a file): {src}", file=sys.stderr)
            continue
        if src.suffix.lower() not in SUPPORTED:
            print(f"  skipped (unsupported {src.suffix}): {src.name}", file=sys.stderr)
            continue
        ok, why = _looks_like_a_resume(src)
        if not ok and not args.force:
            print(f"  REFUSED  {src.name}\n           {why}", file=sys.stderr)
            continue
        dest = RESUME_DIR / src.name
        if dest.exists() and dest.samefile(src):
            continue
        shutil.copy2(src, dest)
        print(f"  added: {src.name}")

    present = [p for p in RESUME_DIR.iterdir()
               if p.is_file() and p.suffix.lower() in SUPPORTED]
    if not present:
        print("\nNo resumes in candidate/resumes/. Pass a file path:\n"
              "  python scripts/add_resume.py ~/Downloads/Your_Resume.pdf",
              file=sys.stderr)
        return 1

    print(f"\nIngesting {len(present)} resume(s)...\n")
    stored = ingest_all(get_db(), use_claude=not args.no_claude,
                        force=args.reingest or bool(args.files))

    for r in stored:
        meta = r.meta or {}
        print(f"  {r.name}")
        print(f"    category : {r.category}")
        print(f"    pages    : {r.page_count}    words: {meta.get('word_count', '?')}")
        skills = meta.get("skills", [])
        if skills:
            print(f"    skills   : {', '.join(skills[:16])}")
        titles = meta.get("titles", [])
        if titles:
            print(f"    titles   : {' | '.join(t[:44] for t in titles[:3])}")
        print()

    print(f"{len(stored)} resume(s) ready.\nNext: python scripts/initialize.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
