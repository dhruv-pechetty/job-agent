"""The verified candidate knowledge base.

Everything the agent is allowed to assert about the candidate comes from here.
The loader treats the string ``"UNKNOWN"``, empty strings and empty lists as
*absent*, so a half-filled template can never be mistaken for real data - the
question engine will escalate to the human instead.

Nothing in this module ever writes an answer the human did not supply.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.config import CANDIDATE_DIR
from core.errors import CandidateDataMissing
from core.logging_setup import get_logger

log = get_logger(__name__)

UNKNOWN = "UNKNOWN"

#: Question categories that must never be inferred - see SENSITIVE QUESTIONS.
SENSITIVE_CATEGORIES = {
    "work_authorization",
    "sponsorship",
    "immigration",
    "criminal_history",
    "disability",
    "veteran_status",
    "demographics",
    "salary_history",
    "legal",
    "background_disclosure",
}


def is_known(value: Any) -> bool:
    """Whether a knowledge-base value counts as real information."""
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().upper() != UNKNOWN and value.strip() != ""
    if isinstance(value, (list, dict)):
        return len(value) > 0
    return True


def _read(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CandidateDataMissing(f"{path.name} is not valid JSON: {exc}") from exc
    # Template files carry a leading `_instructions` key; drop it.
    return {k: v for k, v in data.items() if not k.startswith("_")}


@dataclass
class CandidateProfile:
    """In-memory view over ``candidate/*.json``."""

    profile: Dict[str, Any] = field(default_factory=dict)
    education: Dict[str, Any] = field(default_factory=dict)
    experience: Dict[str, Any] = field(default_factory=dict)
    skills: Dict[str, Any] = field(default_factory=dict)
    work_authorization: Dict[str, Any] = field(default_factory=dict)
    preferences: Dict[str, Any] = field(default_factory=dict)
    verified_answers: Dict[str, Any] = field(default_factory=dict)

    # -- identity --------------------------------------------------------
    @property
    def full_name(self) -> Optional[str]:
        return self.get("profile.full_name")

    @property
    def email(self) -> Optional[str]:
        return self.get("profile.email")

    @property
    def phone(self) -> Optional[str]:
        return self.get("profile.phone")

    @property
    def location_string(self) -> Optional[str]:
        loc = self.profile.get("location", {}) or {}
        parts = [loc.get(k) for k in ("city", "state", "country")]
        parts = [p for p in parts if is_known(p)]
        return ", ".join(parts) if parts else None

    # -- structured sections --------------------------------------------
    @property
    def degrees(self) -> List[Dict[str, Any]]:
        return [d for d in self.education.get("degrees", []) if is_known(d.get("institution"))]

    @property
    def positions(self) -> List[Dict[str, Any]]:
        return list(self.experience.get("positions", []))

    @property
    def projects(self) -> List[Dict[str, Any]]:
        return list(self.experience.get("projects", []))

    @property
    def all_skills(self) -> List[str]:
        """Flatten every skill bucket into one deduplicated list."""
        out: List[str] = []
        for key, value in self.skills.items():
            if isinstance(value, list):
                out.extend(str(v) for v in value if is_known(v))
        seen, unique = set(), []
        for skill in out:
            key = skill.lower().strip()
            if key not in seen:
                seen.add(key)
                unique.append(skill)
        return unique

    @property
    def graduation_date(self) -> Optional[str]:
        for degree in self.degrees:
            for key in ("graduation_expected", "end_date"):
                if is_known(degree.get(key)):
                    return str(degree[key])
        return None

    @property
    def years_of_experience(self) -> float:
        """Total professional experience in years, from dated positions only.

        Internships count. Anything without parseable dates is skipped rather
        than guessed at.
        """
        from datetime import date

        total_months = 0
        for pos in self.positions:
            start, end = pos.get("start_date"), pos.get("end_date")
            if not is_known(start):
                continue
            try:
                s_y, s_m = _parse_ym(str(start))
                if not is_known(end) or str(end).lower() in {"present", "current"}:
                    today = date.today()
                    e_y, e_m = today.year, today.month
                else:
                    e_y, e_m = _parse_ym(str(end))
                total_months += max(0, (e_y - s_y) * 12 + (e_m - s_m))
            except (ValueError, TypeError):
                continue
        return round(total_months / 12.0, 1)

    # -- work authorization ---------------------------------------------
    @property
    def authorized_to_work_us(self) -> Optional[bool]:
        return _tri_state(self.work_authorization.get("authorized_to_work_us"))

    @property
    def requires_sponsorship_now(self) -> Optional[bool]:
        return _tri_state(self.work_authorization.get("requires_sponsorship_now"))

    @property
    def requires_sponsorship_future(self) -> Optional[bool]:
        return _tri_state(self.work_authorization.get("requires_sponsorship_future"))

    @property
    def work_authorization_known(self) -> bool:
        """True only when the three critical authorization answers all exist."""
        return all(
            v is not None
            for v in (
                self.authorized_to_work_us,
                self.requires_sponsorship_now,
                self.requires_sponsorship_future,
            )
        )

    # -- generic access --------------------------------------------------
    def get(self, dotted: str, default: Any = None) -> Any:
        """Look up ``"profile.location.city"`` style paths, honouring UNKNOWN."""
        section, _, rest = dotted.partition(".")
        node: Any = getattr(self, section, None)
        if node is None:
            return default
        for part in rest.split(".") if rest else []:
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node if is_known(node) else default

    # -- completeness ----------------------------------------------------
    def missing_fields(self) -> List[str]:
        """Everything the agent needs before it can apply to anything."""
        missing: List[str] = []
        checks = {
            "profile.full_name": self.full_name,
            "profile.email": self.email,
            "profile.phone": self.phone,
            "profile.location": self.location_string,
            "education.degrees": self.degrees or None,
            "skills": self.all_skills or None,
            "work_authorization.authorized_to_work_us": self.authorized_to_work_us,
            "work_authorization.requires_sponsorship_now": self.requires_sponsorship_now,
            "work_authorization.requires_sponsorship_future": self.requires_sponsorship_future,
            "preferences.target_roles": self.preferences.get("target_roles") or None,
            "preferences.earliest_start_date": self.get("preferences.earliest_start_date"),
        }
        # `False` is a real answer (e.g. requires_sponsorship_now = no), so only
        # `None` - meaning UNKNOWN - counts as missing.
        for name, value in checks.items():
            if value is None:
                missing.append(name)
        return missing

    @property
    def is_complete(self) -> bool:
        return not self.missing_fields()

    # -- prompt material --------------------------------------------------
    def to_prompt_context(self, *, include_sensitive: bool = False) -> str:
        """Render the knowledge base as the verified-facts block for Claude.

        Sensitive detail (work authorization specifics) is withheld unless the
        caller genuinely needs it, so it does not leak into e.g. cover letters.
        """
        blocks: List[str] = ["=== VERIFIED CANDIDATE INFORMATION ==="]

        blocks.append(f"Name: {self.full_name or UNKNOWN}")
        blocks.append(f"Location: {self.location_string or UNKNOWN}")
        summary = self.get("profile.professional_summary")
        if summary:
            blocks.append(f"Summary: {summary}")

        if self.degrees:
            blocks.append("\n-- Education --")
            for d in self.degrees:
                line = f"{d.get('degree', UNKNOWN)} in {d.get('field', UNKNOWN)}, {d.get('institution', UNKNOWN)}"
                if is_known(d.get("graduation_expected")):
                    line += f" (expected {d['graduation_expected']})"
                elif is_known(d.get("end_date")):
                    line += f" ({d['end_date']})"
                if is_known(d.get("gpa")):
                    line += f", GPA {d['gpa']}"
                blocks.append(line)
                if d.get("relevant_coursework"):
                    blocks.append(f"  Coursework: {', '.join(d['relevant_coursework'])}")

        if self.positions:
            blocks.append("\n-- Experience --")
            for p in self.positions:
                blocks.append(
                    f"{p.get('title', UNKNOWN)} at {p.get('company', UNKNOWN)} "
                    f"({p.get('start_date', UNKNOWN)} to {p.get('end_date', 'present')})"
                )
                for bullet in p.get("highlights", []) or p.get("bullets", []):
                    blocks.append(f"  - {bullet}")
        else:
            blocks.append("\n-- Experience --\n(no professional positions recorded)")

        if self.projects:
            blocks.append("\n-- Projects --")
            for pr in self.projects:
                blocks.append(f"{pr.get('name', UNKNOWN)}: {pr.get('description', '')}")
                if pr.get("technologies"):
                    blocks.append(f"  Tech: {', '.join(pr['technologies'])}")

        if self.all_skills:
            blocks.append("\n-- Skills --")
            for bucket, values in self.skills.items():
                if isinstance(values, list) and values:
                    blocks.append(f"{bucket.replace('_', ' ').title()}: {', '.join(map(str, values))}")

        blocks.append(f"\nYears of professional experience (computed): {self.years_of_experience}")

        if include_sensitive and self.work_authorization:
            blocks.append("\n-- Work Authorization (SENSITIVE) --")
            for key, value in self.work_authorization.items():
                if is_known(value):
                    blocks.append(f"{key}: {value}")

        blocks.append(
            "\n=== END VERIFIED INFORMATION ===\n"
            "Anything not stated above is UNKNOWN and must not be asserted."
        )
        return "\n".join(blocks)


def _parse_ym(value: str) -> tuple[int, int]:
    """Parse ``2025-06``, ``2025/06``, ``06/2025`` or ``2025`` into (year, month)."""
    value = value.strip()
    parts = [p for p in value.replace("/", "-").split("-") if p]
    if len(parts) == 1:
        return int(parts[0]), 1
    a, b = int(parts[0]), int(parts[1])
    return (a, b) if a > 31 else (b, a)


def _tri_state(value: Any) -> Optional[bool]:
    """Map a stored yes/no/UNKNOWN into ``True``/``False``/``None``.

    ``None`` means "we do not know" and must trigger a human question - it is
    never treated as "no".
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"yes", "true", "y", "1"}:
        return True
    if text in {"no", "false", "n", "0"}:
        return False
    return None


def load_candidate(directory: Path = CANDIDATE_DIR) -> CandidateProfile:
    """Read every ``candidate/*.json`` file into a :class:`CandidateProfile`."""
    return CandidateProfile(
        profile=_read(directory / "profile.json"),
        education=_read(directory / "education.json"),
        experience=_read(directory / "experience.json"),
        skills=_read(directory / "skills.json"),
        work_authorization=_read(directory / "work_authorization.json"),
        preferences=_read(directory / "preferences.json"),
        verified_answers=_read(directory / "verified_answers.json"),
    )
