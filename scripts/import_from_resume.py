#!/usr/bin/env python3
"""Draft your candidate profile from your resumes.

Reads the resumes in ``candidate/resumes/``, asks Claude to extract only what
is literally stated in them, and writes ``*.draft.json`` files next to the real
ones. Nothing is written to the live candidate files - you review the drafts and
promote them with ``--apply``.

This exists so you do not retype information your resume already contains. It
will not invent anything: any field the resume does not state comes out as
UNKNOWN, and work authorization is never extracted at all, because a resume
cannot establish it.

    python scripts/import_from_resume.py            # write drafts
    python scripts/import_from_resume.py --show     # print the drafts
    python scripts/import_from_resume.py --apply    # promote drafts to live files
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import CANDIDATE_DIR, RESUME_DIR  # noqa: E402
from core.logging_setup import get_logger, setup_logging  # noqa: E402
from agent.claude_client import get_claude  # noqa: E402
from agent.resume_ingest import SUPPORTED_SUFFIXES, extract_text  # noqa: E402

log = get_logger(__name__)

#: Files we will draft. Work authorization is deliberately absent - a resume
#: never establishes immigration status, so the human must supply it.
DRAFTABLE = ["profile", "education", "experience", "skills"]

EXTRACTION_SCHEMA = """{
  "profile": {
    "full_name": "", "email": "", "phone": "",
    "location": {"city": "", "state": "", "country": "", "zip": ""},
    "linkedin_url": "", "github_url": "", "portfolio_url": "",
    "professional_summary": ""
  },
  "education": {"degrees": [{
    "institution": "", "degree": "", "field": "", "gpa": "", "gpa_scale": "4.0",
    "start_date": "YYYY-MM", "end_date": "YYYY-MM", "graduation_expected": "YYYY-MM",
    "location": "", "honors": [], "relevant_coursework": []
  }]},
  "experience": {
    "positions": [{
      "title": "", "company": "", "location": "", "employment_type": "",
      "start_date": "YYYY-MM", "end_date": "YYYY-MM or present",
      "highlights": ["exact bullet text from the resume"]
    }],
    "projects": [{"name": "", "description": "", "technologies": [], "url": ""}]
  },
  "skills": {
    "programming_languages": [], "frameworks_libraries": [], "ai_ml": [],
    "databases": [], "cloud_platforms": [], "tools": [], "certifications": [],
    "languages": []
  }
}"""

PROMPT = """Extract structured information from these resumes.

RULES - these matter more than completeness:
- Only extract what the resumes literally state.
- Use the exact string "UNKNOWN" for any field the resumes do not state.
- Use [] for any list the resumes do not populate.
- Do not infer, estimate, round, or normalise dates beyond reformatting them.
- Do not invent skills, employers, titles, metrics, GPAs or coursework.
- Copy achievement bullets close to verbatim. Do not embellish them.
- If two resumes disagree about a fact, use the value from the most recent one
  and note the disagreement in "_conflicts".
- Merge the resumes into one profile: the same person wrote all of them.

Add a top-level "_conflicts": [] listing any contradictions you found.

=== RESUMES ===
{resumes}
=== END RESUMES ===
"""


def load_resume_texts() -> List[tuple[str, str]]:
    files = sorted(
        p for p in RESUME_DIR.glob("*")
        if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES and not p.name.startswith(".")
    )
    out: List[tuple[str, str]] = []
    for path in files:
        try:
            text, _ = extract_text(path)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not read %s: %s", path.name, exc)
            continue
        if len(text.strip()) < 100:
            log.warning("%s produced almost no text - is it a scanned image?", path.name)
            continue
        out.append((path.name, text))
    return out


def extract(resume_texts: List[tuple[str, str]]) -> Dict[str, Any]:
    claude = get_claude()
    if not claude.available:
        print("ANTHROPIC_API_KEY is not set, so I cannot read your resumes.\n"
              "Fill in candidate/*.json by hand instead.", file=sys.stderr)
        raise SystemExit(1)

    blob = "\n\n".join(
        f"--- {name} ---\n{text[:20000]}" for name, text in resume_texts
    )
    return claude.complete_json(
        PROMPT.format(resumes=blob),
        schema_hint=EXTRACTION_SCHEMA,
        max_tokens=8000,
        temperature=0.0,
    )


def write_drafts(data: Dict[str, Any]) -> List[Path]:
    written: List[Path] = []
    for section in DRAFTABLE:
        payload = data.get(section)
        if not payload:
            continue
        path = CANDIDATE_DIR / f"{section}.draft.json"
        payload = dict(payload)
        payload["_instructions"] = (
            "DRAFT extracted from your resumes. Review every field, correct anything "
            "wrong, then promote it with: python scripts/import_from_resume.py --apply"
        )
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        written.append(path)
    return written


def apply_drafts() -> int:
    applied = 0
    for section in DRAFTABLE:
        draft = CANDIDATE_DIR / f"{section}.draft.json"
        live = CANDIDATE_DIR / f"{section}.json"
        if not draft.exists():
            continue
        if live.exists():
            backup = CANDIDATE_DIR / f"{section}.json.bak"
            shutil.copy2(live, backup)
            print(f"  backed up {live.name} -> {backup.name}")
        shutil.copy2(draft, live)
        print(f"  applied  {draft.name} -> {live.name}")
        applied += 1
    return applied


def main() -> int:
    parser = argparse.ArgumentParser(description="Draft candidate data from your resumes.")
    parser.add_argument("--show", action="store_true", help="Print existing drafts.")
    parser.add_argument("--apply", action="store_true", help="Promote drafts to live files.")
    args = parser.parse_args()

    setup_logging("INFO")

    if args.apply:
        count = apply_drafts()
        if not count:
            print("No drafts to apply. Run without --apply first.")
            return 1
        print(f"\nApplied {count} file(s).\n"
              "Now fill in the two things a resume cannot tell me:\n"
              "  - candidate/work_authorization.json\n"
              "  - candidate/preferences.json\n\n"
              "Then run: python scripts/initialize.py")
        return 0

    if args.show:
        for section in DRAFTABLE:
            path = CANDIDATE_DIR / f"{section}.draft.json"
            if path.exists():
                print(f"\n===== {path.name} =====")
                print(path.read_text(encoding="utf-8"))
        return 0

    resumes = load_resume_texts()
    if not resumes:
        print(f"No readable resumes in {RESUME_DIR}.\n"
              "Put your resume PDFs there and try again.", file=sys.stderr)
        return 1

    print(f"Reading {len(resumes)} resume(s): {', '.join(n for n, _ in resumes)}\n")
    data = extract(resumes)

    conflicts = data.get("_conflicts") or []
    written = write_drafts(data)

    print("Drafts written:")
    for path in written:
        print(f"  {path.relative_to(CANDIDATE_DIR.parent)}")

    if conflicts:
        print("\nContradictions found between your resumes - resolve these yourself:")
        for conflict in conflicts:
            print(f"  - {conflict}")

    unknowns = _count_unknowns(data)
    if unknowns:
        print(f"\n{unknowns} field(s) came back UNKNOWN because your resumes do not state them.")
        print("That is expected. Fill them in yourself rather than guessing.")

    print(
        "\nNEXT:\n"
        "  1. Review the .draft.json files and fix anything wrong.\n"
        "  2. python scripts/import_from_resume.py --apply\n"
        "  3. Fill in candidate/work_authorization.json and preferences.json by hand -\n"
        "     a resume cannot establish either, and I will not guess at them.\n"
        "  4. python scripts/initialize.py"
    )
    return 0


def _count_unknowns(node: Any) -> int:
    if isinstance(node, str):
        return 1 if node.strip().upper() == "UNKNOWN" else 0
    if isinstance(node, dict):
        return sum(_count_unknowns(v) for v in node.values())
    if isinstance(node, list):
        return sum(_count_unknowns(v) for v in node)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
