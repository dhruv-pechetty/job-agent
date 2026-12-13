#!/usr/bin/env python3
"""Add a verified answer to a common application question.

Answers stored here are the only ones the agent will use without asking you.
Conflicting answers are never overwritten silently - you have to confirm.

    python scripts/add_answer.py "Are you authorized to work in the US?" "Yes"
    python scripts/add_answer.py --list
    python scripts/add_answer.py --seed        # add the standard question set
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.logging_setup import setup_logging  # noqa: E402
from agent.question_engine import classify  # noqa: E402
from database.database import get_db, normalize_question  # noqa: E402

#: The questions almost every application asks. Seeding these as prompts (not
#: answers) tells you exactly what to supply.
STANDARD_QUESTIONS = [
    ("Are you legally authorized to work in the United States?", "work_authorization"),
    ("Will you now or in the future require sponsorship for employment visa status?", "sponsorship"),
    ("Do you require visa sponsorship?", "sponsorship"),
    ("Are you willing to relocate?", "preferences"),
    ("What is your expected graduation date?", "education"),
    ("What are your salary expectations?", "compensation"),
    ("When can you start?", "availability"),
    ("How did you hear about this position?", "general"),
    ("Have you previously worked for this company?", "general"),
    ("Are you at least 18 years of age?", "general"),
    ("Do you have a valid driver's license?", "general"),
    ("Have you ever been convicted of a felony?", "criminal_history"),
]


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage verified application answers.")
    parser.add_argument("question", nargs="?", help="The question text.")
    parser.add_argument("answer", nargs="?", help="Your answer.")
    parser.add_argument("--category", default=None, help="Category label.")
    parser.add_argument("--list", action="store_true", help="List stored answers.")
    parser.add_argument("--seed", action="store_true",
                        help="Show the standard questions and which are unanswered.")
    parser.add_argument("--force", action="store_true",
                        help="Overwrite an existing, different answer.")
    args = parser.parse_args()

    setup_logging("WARNING")
    db = get_db()

    if args.list:
        answers = db.list_candidate_answers()
        if not answers:
            print("No verified answers stored yet.")
            return 0
        print(f"{len(answers)} verified answer(s):\n")
        for row in answers:
            flag = " [SENSITIVE]" if row.is_sensitive else ""
            print(f"  Q: {row.question}")
            print(f"  A: {row.answer}   ({row.category or 'uncategorized'}){flag}\n")
        return 0

    if args.seed:
        print("Standard application questions:\n")
        for question, category in STANDARD_QUESTIONS:
            stored = db.find_candidate_answer(normalize_question(question))
            status = f"ANSWERED: {stored.answer}" if stored else "-- not answered --"
            print(f"  [{category:<18}] {question}")
            print(f"      {status}\n")
        print("Add one with:\n  python scripts/add_answer.py \"<question>\" \"<answer>\"")
        return 0

    if not args.question or not args.answer:
        parser.error("Provide both a question and an answer, or use --list / --seed.")

    category, sensitive = classify(args.question)
    try:
        stored = db.add_candidate_answer(
            args.question, args.answer,
            category=args.category or category,
            is_sensitive=sensitive,
            allow_conflict=args.force,
        )
    except ValueError as exc:
        print(f"\n{exc}\n\nRe-run with --force to overwrite.", file=sys.stderr)
        return 1

    print(f"Stored.\n  Q: {stored.question}\n  A: {stored.answer}")
    print(f"  normalized: {stored.normalized_question}")
    print(f"  category: {stored.category or 'uncategorized'}"
          + ("  [SENSITIVE - never inferred]" if stored.is_sensitive else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
