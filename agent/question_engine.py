"""Application question answering.

Given a question lifted off an application form, decide one of three things:

``ANSWER``    we have a verified answer (or can derive one from the profile)
``GENERATE``  it is an open prose question we can write truthfully from verified facts
``ASK_HUMAN`` we do not know, or the question is sensitive

Resolution order, highest trust first:

1. Exact normalized match in ``candidate_answers`` (human-supplied, verified).
2. Fuzzy match against the same table, above a similarity floor.
3. A direct profile field (name, email, phone, graduation date, ...).
4. Claude generation, but only for non-factual prose questions.
5. Escalate to the human.

Sensitive categories short-circuit to step 5 unless an exact verified answer
exists. Nothing here ever guesses a work-authorization answer.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Sequence

from core.logging_setup import get_logger
from agent.candidate import CandidateProfile, is_known
from agent.claude_client import ClaudeClient, get_claude
from database.database import Database, normalize_question
from database.models import Job

log = get_logger(__name__)

#: Similarity below which a fuzzy verified-answer match is not trusted.
FUZZY_FLOOR = 0.82

#: Confidence below which we escalate rather than fill.
CONFIDENCE_FLOOR = 0.80


class Resolution(str, Enum):
    ANSWER = "ANSWER"
    GENERATE = "GENERATE"
    ASK_HUMAN = "ASK_HUMAN"


@dataclass
class QuestionAnswer:
    """The engine's verdict on one form question."""

    question: str
    resolution: Resolution
    answer: Optional[str] = None
    source: str = ""
    confidence: float = 0.0
    reason: str = ""
    category: Optional[str] = None
    is_sensitive: bool = False
    suggested_options: List[str] = field(default_factory=list)

    @property
    def can_fill(self) -> bool:
        return self.resolution is Resolution.ANSWER and bool(self.answer)


# --------------------------------------------------------------------------- #
# Question classification
# --------------------------------------------------------------------------- #

#: Sensitive question families. These are never inferred - see SENSITIVE QUESTIONS.
SENSITIVE_PATTERNS: Dict[str, List[str]] = {
    "work_authorization": [
        r"authoriz(ed|ation) to work", r"legally (authorized|entitled) to work",
        r"eligible to work", r"right to work", r"work permit",
    ],
    "sponsorship": [
        r"sponsor", r"visa status", r"h-?1b", r"immigration status",
        r"require .{0,20}sponsorship", r"\bopt\b", r"\bcpt\b", r"\bead\b",
        r"\bvisa\b", r"\bf-?1\b", r"\bj-?1\b", r"\bl-?1\b", r"\btn visa\b",
    ],
    # Citizenship and residency are immigration questions even when the words
    # "visa" and "sponsor" never appear. Without these, "Are you a permanent
    # resident?" fell through to profile matching and answered with the
    # candidate's state of residence.
    "citizenship": [
        r"permanent resident", r"green card", r"\bcitizen(ship)?\b",
        r"resident alien", r"lawful permanent", r"country of origin",
        r"national origin", r"dual citizen", r"naturaliz(ed|ation)",
        r"\bus person\b", r"\bu\.s\. person\b",
    ],
    "criminal_history": [
        r"convicted", r"criminal (record|history|conviction)", r"felony",
        r"misdemeanor", r"background check", r"arrested",
    ],
    "disability": [r"disabilit", r"\bada\b", r"accommodation", r"impairment"],
    "veteran_status": [r"veteran", r"military service", r"armed forces", r"protected veteran"],
    "demographics": [
        r"\brace\b", r"ethnicity", r"gender", r"\bsex\b", r"hispanic|latino",
        r"sexual orientation", r"pronouns", r"date of birth", r"\bage\b",
    ],
    "salary_history": [
        r"current (salary|compensation)", r"salary history", r"previous (salary|pay)",
        r"how much .{0,15}(do|did) you (make|earn)",
    ],
    "legal": [
        r"non-?compete", r"non-?disclosure", r"i (certify|agree|acknowledge)",
        r"terms and conditions", r"legally binding", r"under penalty of perjury",
        r"e-?verify", r"i-?9",
    ],
    "salary_expectation": [
        r"(expected|desired|target) (salary|compensation|pay|rate)",
        r"salary (expectation|requirement)",
    ],
}

#: Direct profile lookups. Question pattern -> resolver.
PROFILE_RESOLVERS: List[tuple[str, str]] = [
    # Order matters: the specific name fields must be tried before the generic one.
    (r"\b(first|given)\s*name\b", "first_name"),
    (r"\b(last|family|sur)\s*name\b", "last_name"),
    (r"\b(full|legal|your)\s*name\b|\bname\b", "full_name"),
    (r"e-?mail", "email"),
    (r"phone|mobile|telephone|contact number", "phone"),
    (r"linked-?in", "linkedin_url"),
    (r"github", "github_url"),
    (r"(portfolio|personal website|website)", "portfolio_url"),
    (r"(current )?(city|location|where .{0,20}located)(?!.*\bcitizen)", "location"),
    (r"(address|street)", "address"),
    (r"zip|postal code", "zip"),
    # Word-bounded, and never inside "United States" - an unanchored "state"
    # matched every question that merely mentioned the US and answered it with
    # the candidate's state of residence.
    (r"(?<!united )\b(state|province)\b(?! of (america|the))", "state"),
    (r"country", "country"),
    (r"(school|university|college|institution)", "school"),
    (r"(degree|education level)", "degree"),
    (r"(major|field of study|concentration)", "field_of_study"),
    (r"(graduation|grad) date|expected graduation|when .{0,20}graduate", "graduation_date"),
    (r"\bgpa\b", "gpa"),
    (r"(start date|available to start|earliest .{0,15}start|when can you start)", "start_date"),
    (r"(years of experience|how many years)", "years_experience"),
    (r"(willing|open) to relocat|relocation", "relocation"),
    (r"(expected|desired|target)\s+(salary|compensation|pay|rate)|salary (expectation|requirement)",
     "salary_expectation"),
]


def classify(question: str) -> tuple[Optional[str], bool]:
    """Return ``(category, is_sensitive)`` for a question."""
    lowered = (question or "").lower()
    for category, patterns in SENSITIVE_PATTERNS.items():
        if any(re.search(p, lowered) for p in patterns):
            # Salary expectation is sensitive-ish but answerable from preferences
            # if the human recorded one; the others are hard-gated.
            return category, category != "salary_expectation"
    return None, False


def is_prose_question(question: str) -> bool:
    """Whether this looks like an open-ended essay box rather than a fact field."""
    lowered = (question or "").lower()
    prose_markers = [
        "why do you want", "why are you interested", "tell us about",
        "describe a", "describe your", "what interests you", "what excites you",
        "cover letter", "in your own words", "what makes you", "how would you",
        "share an example", "walk us through", "what draws you",
    ]
    return any(m in lowered for m in prose_markers) or len(question.split()) > 12


# --------------------------------------------------------------------------- #
# The engine
# --------------------------------------------------------------------------- #
class QuestionEngine:
    """Resolves form questions against verified candidate data."""

    def __init__(
        self,
        candidate: CandidateProfile,
        db: Database,
        claude: Optional[ClaudeClient] = None,
        *,
        confidence_floor: float = CONFIDENCE_FLOOR,
    ) -> None:
        self.candidate = candidate
        self.db = db
        self.claude = claude if claude is not None else get_claude()
        self.confidence_floor = confidence_floor

    # ------------------------------------------------------------------ #
    def answer(
        self,
        question: str,
        *,
        options: Optional[Sequence[str]] = None,
        field_type: str = "text",
        job: Optional[Job] = None,
    ) -> QuestionAnswer:
        """Resolve one question."""
        question = (question or "").strip()
        if not question:
            return QuestionAnswer(
                question, Resolution.ASK_HUMAN, reason="Empty question text", confidence=0.0
            )

        category, sensitive = classify(question)
        normalized = normalize_question(question)

        # 1. Exact verified answer - always wins, even for sensitive questions.
        stored = self.db.find_candidate_answer(normalized)
        if stored:
            answer = self._fit_to_options(stored.answer, options)
            if answer is None:
                return QuestionAnswer(
                    question, Resolution.ASK_HUMAN, category=category, is_sensitive=sensitive,
                    reason=(
                        f"Your stored answer is '{stored.answer}' but this field only "
                        f"accepts: {', '.join(options or [])}"
                    ),
                    suggested_options=list(options or []),
                )
            return QuestionAnswer(
                question, Resolution.ANSWER, answer=answer, source="verified_answer",
                confidence=1.0, category=category, is_sensitive=sensitive,
                reason="Exact match in your verified answers",
            )

        # 2. Fuzzy verified answer.
        fuzzy = self._fuzzy_verified(normalized)
        if fuzzy:
            stored_answer, similarity = fuzzy
            # A near-miss is not good enough for a sensitive question.
            if sensitive:
                return QuestionAnswer(
                    question, Resolution.ASK_HUMAN, category=category, is_sensitive=True,
                    confidence=similarity,
                    reason=(
                        f"This is a {category.replace('_', ' ')} question. The closest "
                        f"stored answer is only {similarity:.0%} similar, and I will not "
                        "guess on this category."
                    ),
                    suggested_options=list(options or []),
                )
            answer = self._fit_to_options(stored_answer, options)
            if answer is not None:
                return QuestionAnswer(
                    question, Resolution.ANSWER, answer=answer, source="verified_answer_fuzzy",
                    confidence=similarity, category=category,
                    reason=f"Matched a stored answer with {similarity:.0%} similarity",
                )

        # 3. Sensitive questions with no verified answer stop here.
        if sensitive:
            return QuestionAnswer(
                question, Resolution.ASK_HUMAN, category=category, is_sensitive=True,
                confidence=0.0,
                reason=(
                    f"This is a {category.replace('_', ' ')} question and there is no "
                    "verified answer on file. I never infer answers in this category."
                ),
                suggested_options=list(options or []),
            )

        # 4. Direct profile field.
        profile_answer = self._from_profile(question)
        if profile_answer is not None:
            answer = self._fit_to_options(profile_answer, options)
            if answer is not None:
                return QuestionAnswer(
                    question, Resolution.ANSWER, answer=answer, source="profile",
                    confidence=0.95, category=category,
                    reason="Read directly from your verified profile",
                )

        # 5. Open prose question we can write from verified facts.
        if is_prose_question(question) and field_type in {"textarea", "text"}:
            return QuestionAnswer(
                question, Resolution.GENERATE, source="generated", confidence=0.85,
                category=category,
                reason="Open-ended question; will be written from verified facts only",
            )

        # 6. Give up and ask.
        return QuestionAnswer(
            question, Resolution.ASK_HUMAN, category=category, confidence=0.0,
            reason="No verified answer, and this is not something I can derive or infer",
            suggested_options=list(options or []),
        )

    # ------------------------------------------------------------------ #
    def generate_prose(self, question: str, job: Job, *, max_words: int = 150) -> Optional[str]:
        """Write an open-ended answer using only verified facts."""
        if not self.claude or not self.claude.available:
            return None
        prompt = f"""Answer this application question for the candidate below.

QUESTION: {question}

{self.candidate.to_prompt_context()}

=== JOB ===
Company: {job.company}
Title: {job.title}
Description:
{(job.description or '')[:6000]}
=== END JOB ===

Rules:
- Use only facts from the verified information above.
- Do not invent projects, experiences, metrics, conversations with the company,
  referrals, or knowledge of the company beyond what the job description states.
- Write in first person, plainly, {max_words} words or fewer.
- No greeting, no sign-off - just the answer text.
- If the verified information does not support a real answer, reply with exactly:
  INSUFFICIENT_INFORMATION
"""
        try:
            response = self.claude.complete(prompt, max_tokens=600, temperature=0.4)
        except Exception as exc:  # noqa: BLE001
            log.error("Prose generation failed: %s", exc)
            return None
        text = response.text.strip()
        if "INSUFFICIENT_INFORMATION" in text:
            return None
        return text

    # ------------------------------------------------------------------ #
    def _fuzzy_verified(self, normalized: str) -> Optional[tuple[str, float]]:
        """Best fuzzy match in ``candidate_answers`` above :data:`FUZZY_FLOOR`."""
        stored = self.db.list_candidate_answers()
        if not stored:
            return None
        best_answer, best_ratio = None, 0.0
        for row in stored:
            ratio = difflib.SequenceMatcher(None, normalized, row.normalized_question).ratio()
            if ratio > best_ratio:
                best_answer, best_ratio = row.answer, ratio
        if best_answer is not None and best_ratio >= FUZZY_FLOOR:
            return best_answer, best_ratio
        return None

    # ------------------------------------------------------------------ #
    def _from_profile(self, question: str) -> Optional[str]:
        """Resolve a question against a direct profile field."""
        lowered = re.sub(r"[?:*\s]+$", "", (question or "").lower().strip())
        for pattern, key in PROFILE_RESOLVERS:
            if re.search(pattern, lowered):
                value = self._profile_value(key)
                if value is not None:
                    return value
        return None

    def _profile_value(self, key: str) -> Optional[str]:
        c = self.candidate
        name = c.full_name

        if key == "full_name":
            return name
        if key == "first_name":
            return name.split()[0] if name else None
        if key == "last_name":
            return name.split()[-1] if name and len(name.split()) > 1 else None
        if key == "email":
            return c.email
        if key == "phone":
            return c.phone
        if key in {"linkedin_url", "github_url", "portfolio_url"}:
            return c.get(f"profile.{key}")
        if key == "location":
            return c.location_string
        if key == "address":
            return c.get("profile.location.address")
        if key == "zip":
            return c.get("profile.location.zip")
        if key == "state":
            return c.get("profile.location.state")
        if key == "country":
            return c.get("profile.location.country")
        if key == "graduation_date":
            return c.graduation_date
        if key == "years_experience":
            return str(c.years_of_experience)
        if key == "start_date":
            return c.get("preferences.earliest_start_date")
        if key == "relocation":
            value = c.get("preferences.willing_to_relocate")
            return str(value) if value is not None else None
        if key == "salary_expectation":
            # Only answerable if the human recorded a figure; never estimated.
            low = c.get("preferences.salary_min")
            high = c.get("preferences.salary_max")
            if low and high:
                return f"{low} - {high}"
            return str(low or high) if (low or high) else None

        degrees = c.degrees
        if not degrees:
            return None
        primary = degrees[0]
        if key == "school":
            return primary.get("institution") if is_known(primary.get("institution")) else None
        if key == "degree":
            return primary.get("degree") if is_known(primary.get("degree")) else None
        if key == "field_of_study":
            return primary.get("field") if is_known(primary.get("field")) else None
        if key == "gpa":
            return str(primary.get("gpa")) if is_known(primary.get("gpa")) else None
        return None

    # ------------------------------------------------------------------ #
    @staticmethod
    def _fit_to_options(answer: str, options: Optional[Sequence[str]]) -> Optional[str]:
        """Map a free-text answer onto a select/radio option list.

        Returns ``None`` when the answer cannot be mapped, which escalates to
        the human rather than picking the closest-looking option.
        """
        if not options:
            return answer
        answer_l = str(answer).strip().lower()

        for option in options:
            if str(option).strip().lower() == answer_l:
                return str(option)

        # yes/no forms
        yes_words = {"yes", "true", "y", "1"}
        no_words = {"no", "false", "n", "0"}
        if answer_l in yes_words:
            for option in options:
                if str(option).strip().lower() in yes_words or str(option).strip().lower().startswith("yes"):
                    return str(option)
        if answer_l in no_words:
            for option in options:
                if str(option).strip().lower() in no_words or str(option).strip().lower().startswith("no"):
                    return str(option)

        for option in options:
            option_l = str(option).strip().lower()
            if answer_l and (answer_l in option_l or option_l in answer_l):
                return str(option)

        close = difflib.get_close_matches(answer_l, [str(o).lower() for o in options], n=1, cutoff=0.9)
        if close:
            for option in options:
                if str(option).lower() == close[0]:
                    return str(option)
        return None
