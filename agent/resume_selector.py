"""Pick the best resume for a given job.

Every stored resume is scored against the job description and the winner is
recorded on the application. The score is a relevance percentage, not a match
score - it answers "which of my resumes speaks to this posting", not "should I
apply".

Scoring is deterministic and offline (skill overlap, title overlap, keyword
overlap, category fit) so it works without an API key and is unit-testable.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence

from core.logging_setup import get_logger
from database.models import Job, Resume

log = get_logger(__name__)

#: Which resume categories are natural fits for which role keywords.
CATEGORY_ROLE_AFFINITY: Dict[str, List[str]] = {
    "ai_ml": [
        "ai", "ml", "machine learning", "deep learning", "llm", "generative",
        "nlp", "computer vision", "applied scientist", "research engineer",
    ],
    "data_science": [
        "data scientist", "data science", "statistician", "quantitative",
        "modeling", "analytics engineer", "experimentation",
    ],
    "business_analytics": [
        "business analytics", "analytics", "bi", "business intelligence",
        "reporting", "insights",
    ],
    "business_analyst": [
        "business analyst", "product analyst", "systems analyst", "requirements",
        "process", "operations analyst",
    ],
    "data_analyst": ["data analyst", "reporting analyst", "dashboard", "sql analyst"],
    "software_engineering": [
        "software engineer", "backend", "frontend", "full stack", "developer",
        "platform engineer", "sde",
    ],
}

WEIGHTS = {
    "skills": 0.45,
    "title": 0.20,
    "keywords": 0.20,
    "category": 0.15,
}


@dataclass
class ResumeMatch:
    """One resume's relevance to one job."""

    resume: Resume
    score: float
    components: Dict[str, float]
    matched_skills: List[str]

    @property
    def name(self) -> str:
        return self.resume.name


def _tokenize(text: str) -> set[str]:
    return {
        w for w in re.findall(r"[a-zA-Z][a-zA-Z+#.\-]{2,}", (text or "").lower())
        if len(w) > 3
    }


def _job_text(job: Job) -> str:
    return " ".join(filter(None, [job.title, job.description, job.company]))


def score_resume(resume: Resume, job: Job) -> ResumeMatch:
    """Score one resume against one job, 0-100."""
    job_blob = _job_text(job).lower()
    job_tokens = _tokenize(job_blob)
    meta = resume.meta

    # --- skill overlap: what fraction of the resume's skills the job asks for,
    #     weighted toward the job actually naming them.
    resume_skills = [s.lower() for s in meta.get("skills", [])]
    matched_skills = [s for s in resume_skills if s in job_blob]
    skill_score = (len(matched_skills) / max(len(resume_skills), 1)) * 100 if resume_skills else 0.0
    # A resume that matches many distinct skills should beat a sparse one even
    # if its own list is short, so blend in an absolute count (capped at 12).
    skill_score = 0.6 * skill_score + 0.4 * min(len(matched_skills) / 12.0, 1.0) * 100

    # --- title overlap
    title_words = _tokenize(job.title)
    resume_titles = " ".join(meta.get("titles", []) + meta.get("role_titles", [])).lower()
    resume_title_tokens = _tokenize(resume_titles)
    title_overlap = len(title_words & resume_title_tokens) / max(len(title_words), 1)
    title_score = title_overlap * 100

    # --- general keyword overlap
    resume_keywords = set(meta.get("keywords", []))
    keyword_overlap = (
        len(job_tokens & resume_keywords) / max(min(len(job_tokens), 60), 1)
        if resume_keywords else 0.0
    )
    keyword_score = min(keyword_overlap, 1.0) * 100

    # --- category affinity with the job title
    category = (resume.category or meta.get("category") or "general").lower()
    affinities = CATEGORY_ROLE_AFFINITY.get(category, [])
    title_lower = (job.title or "").lower()
    category_score = 100.0 if any(a in title_lower for a in affinities) else (
        60.0 if any(a in job_blob for a in affinities) else 25.0
    )

    components = {
        "skills": round(skill_score, 1),
        "title": round(title_score, 1),
        "keywords": round(keyword_score, 1),
        "category": round(category_score, 1),
    }
    total = sum(components[k] * WEIGHTS[k] for k in WEIGHTS)

    return ResumeMatch(
        resume=resume,
        score=round(min(total, 100.0), 1),
        components=components,
        matched_skills=matched_skills,
    )


def rank_resumes(resumes: Sequence[Resume], job: Job) -> List[ResumeMatch]:
    """Score every resume and return them best-first."""
    ranked = [score_resume(r, job) for r in resumes]
    ranked.sort(key=lambda m: m.score, reverse=True)
    return ranked


def select_resume(resumes: Sequence[Resume], job: Job) -> Optional[ResumeMatch]:
    """Return the single best resume for this job, or ``None`` if we have none."""
    if not resumes:
        log.error("No resumes available - cannot select one for %s", job.summary())
        return None
    ranked = rank_resumes(resumes, job)
    best = ranked[0]
    log.info(
        "Resume selection for '%s': %s",
        job.summary(),
        ", ".join(f"{m.name} {m.score:.0f}%" for m in ranked[:5]),
    )
    return best


def format_ranking(ranked: Sequence[ResumeMatch], limit: int = 5) -> str:
    """Human-readable ranking block for logs and Telegram."""
    lines = [f"{m.name}: {m.score:.0f}%" for m in ranked[:limit]]
    if ranked:
        lines.append(f"Selected: {ranked[0].name}")
    return "\n".join(lines)
