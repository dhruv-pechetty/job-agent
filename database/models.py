"""Row dataclasses.

Deliberately plain dataclasses rather than an ORM: the schema is small, the
queries are explicit, and this keeps the SQL portable when we move to
PostgreSQL. ``from_row`` accepts a ``sqlite3.Row`` (or any mapping).
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Dict, List, Mapping, Optional, Type, TypeVar

T = TypeVar("T", bound="Model")


def _loads(value: Any, default: Any) -> Any:
    if value in (None, ""):
        return default
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return default


@dataclass
class Model:
    """Base with row <-> dataclass helpers."""

    @classmethod
    def from_row(cls: Type[T], row: Optional[Mapping[str, Any]]) -> Optional[T]:
        if row is None:
            return None
        names = {f.name for f in fields(cls)}
        kwargs = {k: row[k] for k in row.keys() if k in names}  # type: ignore[union-attr]
        return cls(**kwargs)  # type: ignore[arg-type]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Job(Model):
    id: Optional[int] = None
    company: str = ""
    title: str = ""
    location: Optional[str] = None
    url: str = ""
    apply_url: Optional[str] = None
    source: str = ""
    external_job_id: Optional[str] = None
    requisition_id: Optional[str] = None
    description: Optional[str] = None
    employment_type: Optional[str] = None
    remote_type: Optional[str] = None
    salary_text: Optional[str] = None
    posted_date: Optional[str] = None
    deadline: Optional[str] = None
    date_found: str = ""
    last_seen: Optional[str] = None
    match_score: Optional[float] = None
    status: str = "DISCOVERED"
    dedupe_key: str = ""
    is_active: int = 1

    @property
    def best_url(self) -> str:
        """Prefer the direct employer application URL when we have one."""
        return self.apply_url or self.url

    def summary(self) -> str:
        loc = f" - {self.location}" if self.location else ""
        return f"{self.title} @ {self.company}{loc}"


@dataclass
class JobScore(Model):
    job_id: int = 0
    match_score: float = 0.0
    technical_score: Optional[float] = None
    experience_score: Optional[float] = None
    role_score: Optional[float] = None
    education_score: Optional[float] = None
    project_score: Optional[float] = None
    location_score: Optional[float] = None
    authorization_score: Optional[float] = None
    other_score: Optional[float] = None
    label: Optional[str] = None
    reasoning: Optional[str] = None
    hard_fails: Any = None
    unknowns: Any = None
    scored_at: str = ""

    @property
    def hard_fail_list(self) -> List[str]:
        return _loads(self.hard_fails, [])

    @property
    def unknown_list(self) -> List[str]:
        return _loads(self.unknowns, [])

    @property
    def has_hard_fail(self) -> bool:
        return bool(self.hard_fail_list)


@dataclass
class Resume(Model):
    id: Optional[int] = None
    name: str = ""
    file_path: str = ""
    file_hash: Optional[str] = None
    category: Optional[str] = None
    extracted_text: Optional[str] = None
    metadata: Any = None
    page_count: Optional[int] = None
    added_at: str = ""
    updated_at: Optional[str] = None

    @property
    def meta(self) -> Dict[str, Any]:
        return _loads(self.metadata, {})

    @property
    def skills(self) -> List[str]:
        return list(self.meta.get("skills", []))

    @property
    def keywords(self) -> List[str]:
        return list(self.meta.get("keywords", []))


@dataclass
class CoverLetter(Model):
    id: Optional[int] = None
    application_id: Optional[int] = None
    job_id: Optional[int] = None
    file_path: Optional[str] = None
    pdf_path: Optional[str] = None
    body: str = ""
    model: Optional[str] = None
    created_at: str = ""
    audit_passed: int = 0
    audit_notes: Optional[str] = None


@dataclass
class Application(Model):
    id: Optional[int] = None
    job_id: int = 0
    resume_id: Optional[int] = None
    cover_letter_id: Optional[int] = None
    status: str = "DISCOVERED"
    previous_status: Optional[str] = None
    started_at: Optional[str] = None
    submitted_at: Optional[str] = None
    updated_at: str = ""
    confirmation_id: Optional[str] = None
    confirmation_text: Optional[str] = None
    attempt_count: int = 0
    last_error: Optional[str] = None
    form_snapshot: Any = None
    notes: Optional[str] = None

    @property
    def filled_fields(self) -> Dict[str, Any]:
        return _loads(self.form_snapshot, {})


@dataclass
class CandidateAnswer(Model):
    id: Optional[int] = None
    question: str = ""
    normalized_question: str = ""
    answer: str = ""
    category: Optional[str] = None
    source: str = "human"
    verified: int = 1
    is_sensitive: int = 0
    date_added: str = ""
    date_updated: Optional[str] = None
    superseded_by: Optional[int] = None


@dataclass
class ApplicationQuestion(Model):
    id: Optional[int] = None
    application_id: int = 0
    question: str = ""
    normalized_question: Optional[str] = None
    field_selector: Optional[str] = None
    field_type: Optional[str] = None
    options: Any = None
    answer: Optional[str] = None
    answer_source: Optional[str] = None
    confidence: Optional[float] = None
    is_sensitive: int = 0
    answered_at: Optional[str] = None
    created_at: str = ""

    @property
    def option_list(self) -> List[str]:
        return _loads(self.options, [])


@dataclass
class HumanRequest(Model):
    id: Optional[int] = None
    request_uid: str = ""
    application_id: Optional[int] = None
    question_id: Optional[int] = None
    question: str = ""
    reason: Optional[str] = None
    suggested_options: Any = None
    status: str = "PENDING"
    answer: Optional[str] = None
    persist_answer: int = 0
    created_at: str = ""
    answered_at: Optional[str] = None
    expires_at: Optional[str] = None

    @property
    def option_list(self) -> List[str]:
        return _loads(self.suggested_options, [])


@dataclass
class AgentEvent(Model):
    id: Optional[int] = None
    timestamp: str = ""
    type: str = ""
    application_id: Optional[int] = None
    job_id: Optional[int] = None
    message: Optional[str] = None
    metadata: Any = None

    @property
    def meta(self) -> Dict[str, Any]:
        return _loads(self.metadata, {})


@dataclass
class MatchBreakdown:
    """In-memory result of the matching engine before it is persisted."""

    total: float = 0.0
    dimensions: Dict[str, float] = field(default_factory=dict)
    label: str = "SKIP"
    reasoning: str = ""
    hard_fails: List[str] = field(default_factory=list)
    unknowns: List[str] = field(default_factory=list)

    @property
    def passes_hard_requirements(self) -> bool:
        return not self.hard_fails
