"""SQLite data-access layer.

Design notes
------------
* One :class:`Database` instance per process; connections are thread-local so
  the Playwright worker, the Telegram poller and the scheduler can all share it.
* WAL mode + ``busy_timeout`` so concurrent readers never block on the writer.
* All SQL lives here. Callers get dataclasses back, never raw rows.
* Schema is applied from ``database/migrations/*.sql`` in filename order and is
  idempotent, so startup can always run it.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence

from core.config import get_settings
from core.logging_setup import get_logger
from core.states import AppState, HumanRequestStatus, JobState, assert_transition
from database.models import (
    AgentEvent,
    Application,
    ApplicationQuestion,
    CandidateAnswer,
    CoverLetter,
    HumanRequest,
    Job,
    JobScore,
    MatchBreakdown,
    Resume,
)

log = get_logger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def utcnow() -> str:
    """Timestamp string used across every table."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def normalize_question(text: str) -> str:
    """Collapse a form question to a comparable key.

    Lowercases, strips punctuation and filler words, and squeezes whitespace so
    that "Are you authorized to work in the U.S.?" and "are you legally
    authorized to work in the US" land close together.
    """
    text = (text or "").lower().strip()
    # Fold country abbreviations *before* punctuation is stripped, otherwise
    # "u.s." becomes "u s" and no longer matches "us".
    text = text.replace("u.s.a.", "usa").replace("u.s.", "us").replace("u.k.", "uk")
    text = re.sub(r"[\*\(\)\[\]:;,.?!\"'/]", " ", text)
    text = re.sub(r"\bu\s+s\s+a\b", "usa", text)
    text = re.sub(r"\bu\s+s\b", "us", text)
    text = text.replace("united states", "us").replace("legally ", "")
    filler = {
        "the", "a", "an", "please", "kindly", "do", "does", "did", "you", "your",
        "if", "of", "is", "are", "was", "were", "in", "to", "for", "and", "or",
        "would", "will", "can", "could", "this", "that", "at", "on", "with",
        "required", "field", "optional",
    }
    words = [w for w in re.split(r"\s+", text) if w and w not in filler]
    return " ".join(words).strip()


def make_dedupe_key(company: str, title: str, url: str, external_id: str = "") -> str:
    """Stable key used to recognise the same posting seen twice.

    Company + title + external id is the primary signal; the URL path (without
    query string, which carries tracking parameters) is the tiebreaker.
    """
    company_n = re.sub(r"[^a-z0-9]", "", (company or "").lower())
    title_n = re.sub(r"[^a-z0-9]", "", (title or "").lower())
    ext = re.sub(r"[^a-z0-9]", "", (external_id or "").lower())
    url_path = re.sub(r"\?.*$", "", (url or "").lower()).rstrip("/")
    basis = f"{company_n}|{title_n}|{ext or url_path}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]


class Database:
    """Thread-safe SQLite wrapper."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path else get_settings().database_path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._write_lock = threading.RLock()
        self.migrate()

    # ------------------------------------------------------------------ #
    # Connection handling
    # ------------------------------------------------------------------ #
    @property
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self.path), timeout=30.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = conn
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Serialise writers and roll back on error."""
        with self._write_lock:
            conn = self.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except Exception:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    # ------------------------------------------------------------------ #
    # Schema
    # ------------------------------------------------------------------ #
    def migrate(self) -> None:
        """Apply every ``.sql`` file in ``migrations/`` in filename order."""
        if not MIGRATIONS_DIR.exists():
            return
        for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
            self.conn.executescript(sql_file.read_text(encoding="utf-8"))
        log.debug("Schema up to date (%s)", self.path)

    def _query(self, sql: str, params: Sequence[Any] = ()) -> List[sqlite3.Row]:
        return list(self.conn.execute(sql, params).fetchall())

    def _one(self, sql: str, params: Sequence[Any] = ()) -> Optional[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchone()

    # ------------------------------------------------------------------ #
    # Jobs
    # ------------------------------------------------------------------ #
    def upsert_job(self, job: Job) -> tuple[Job, bool]:
        """Insert a job, or return the existing row if we have seen it.

        Returns ``(job, created)``. Deduplication is by ``dedupe_key`` - see
        :func:`make_dedupe_key`.
        """
        if not job.dedupe_key:
            job.dedupe_key = make_dedupe_key(
                job.company, job.title, job.url, job.external_job_id or ""
            )
        job.date_found = job.date_found or utcnow()

        existing = self.get_job_by_dedupe_key(job.dedupe_key)
        if existing:
            with self.transaction() as conn:
                conn.execute(
                    "UPDATE jobs SET last_seen = ?, is_active = 1,"
                    " apply_url = COALESCE(?, apply_url),"
                    " description = COALESCE(?, description)"
                    " WHERE id = ?",
                    (utcnow(), job.apply_url, job.description, existing.id),
                )
            return self.get_job(existing.id), False  # type: ignore[arg-type,return-value]

        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO jobs (company, title, location, url, apply_url, source,
                                  external_job_id, requisition_id, description,
                                  employment_type, remote_type, salary_text,
                                  posted_date, deadline, date_found, last_seen,
                                  match_score, status, dedupe_key, is_active)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)
                """,
                (
                    job.company, job.title, job.location, job.url, job.apply_url,
                    job.source, job.external_job_id, job.requisition_id,
                    job.description, job.employment_type, job.remote_type,
                    job.salary_text, job.posted_date, job.deadline,
                    job.date_found, utcnow(), job.match_score,
                    job.status or JobState.DISCOVERED.value, job.dedupe_key,
                ),
            )
            job_id = int(cur.lastrowid)
        return self.get_job(job_id), True  # type: ignore[return-value]

    def get_job(self, job_id: int) -> Optional[Job]:
        return Job.from_row(self._one("SELECT * FROM jobs WHERE id = ?", (job_id,)))

    def get_job_by_dedupe_key(self, key: str) -> Optional[Job]:
        return Job.from_row(self._one("SELECT * FROM jobs WHERE dedupe_key = ?", (key,)))

    def job_exists(self, company: str, title: str, url: str, external_id: str = "") -> bool:
        return self.get_job_by_dedupe_key(make_dedupe_key(company, title, url, external_id)) is not None

    def list_jobs(
        self,
        status: Optional[str] = None,
        min_score: Optional[float] = None,
        limit: int = 50,
        order: str = "date_found DESC",
    ) -> List[Job]:
        sql = "SELECT * FROM jobs WHERE 1=1"
        params: List[Any] = []
        if status:
            sql += " AND status = ?"
            params.append(status)
        if min_score is not None:
            sql += " AND match_score >= ?"
            params.append(min_score)
        sql += f" ORDER BY {order} LIMIT ?"
        params.append(limit)
        return [Job.from_row(r) for r in self._query(sql, params)]  # type: ignore[misc]

    def top_jobs(self, limit: int = 10) -> List[Job]:
        return self.list_jobs(limit=limit, order="match_score DESC NULLS LAST")

    def set_job_status(self, job_id: int, status: JobState | str) -> None:
        value = status.value if isinstance(status, JobState) else status
        with self.transaction() as conn:
            conn.execute("UPDATE jobs SET status = ? WHERE id = ?", (value, job_id))

    def mark_job_inactive(self, job_id: int) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE jobs SET is_active = 0, status = ? WHERE id = ?",
                (JobState.CLOSED.value, job_id),
            )

    # ------------------------------------------------------------------ #
    # Scores
    # ------------------------------------------------------------------ #
    def save_score(self, job_id: int, breakdown: MatchBreakdown) -> None:
        d = breakdown.dimensions
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO job_scores (job_id, match_score, technical_score,
                    experience_score, role_score, education_score, project_score,
                    location_score, authorization_score, other_score, label,
                    reasoning, hard_fails, unknowns, scored_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT (job_id) DO UPDATE SET
                    match_score=excluded.match_score,
                    technical_score=excluded.technical_score,
                    experience_score=excluded.experience_score,
                    role_score=excluded.role_score,
                    education_score=excluded.education_score,
                    project_score=excluded.project_score,
                    location_score=excluded.location_score,
                    authorization_score=excluded.authorization_score,
                    other_score=excluded.other_score,
                    label=excluded.label,
                    reasoning=excluded.reasoning,
                    hard_fails=excluded.hard_fails,
                    unknowns=excluded.unknowns,
                    scored_at=excluded.scored_at
                """,
                (
                    job_id, breakdown.total,
                    d.get("technical_skills"), d.get("experience"),
                    d.get("role_alignment"), d.get("education"),
                    d.get("project_alignment"), d.get("location_preferences"),
                    d.get("work_authorization"), d.get("other_qualifications"),
                    breakdown.label, breakdown.reasoning,
                    json.dumps(breakdown.hard_fails), json.dumps(breakdown.unknowns),
                    utcnow(),
                ),
            )
            conn.execute(
                "UPDATE jobs SET match_score = ? WHERE id = ?", (breakdown.total, job_id)
            )

    def get_score(self, job_id: int) -> Optional[JobScore]:
        return JobScore.from_row(self._one("SELECT * FROM job_scores WHERE job_id = ?", (job_id,)))

    # ------------------------------------------------------------------ #
    # Resumes
    # ------------------------------------------------------------------ #
    def upsert_resume(self, resume: Resume) -> Resume:
        existing = self._one("SELECT * FROM resumes WHERE name = ?", (resume.name,))
        meta = json.dumps(resume.metadata) if not isinstance(resume.metadata, str) else resume.metadata
        with self.transaction() as conn:
            if existing:
                conn.execute(
                    """UPDATE resumes SET file_path=?, file_hash=?, category=?,
                       extracted_text=?, metadata=?, page_count=?, updated_at=?
                       WHERE id=?""",
                    (resume.file_path, resume.file_hash, resume.category,
                     resume.extracted_text, meta, resume.page_count, utcnow(),
                     existing["id"]),
                )
                resume_id = int(existing["id"])
            else:
                cur = conn.execute(
                    """INSERT INTO resumes (name, file_path, file_hash, category,
                       extracted_text, metadata, page_count, added_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (resume.name, resume.file_path, resume.file_hash, resume.category,
                     resume.extracted_text, meta, resume.page_count, utcnow(), utcnow()),
                )
                resume_id = int(cur.lastrowid)
        return self.get_resume(resume_id)  # type: ignore[return-value]

    def get_resume(self, resume_id: int) -> Optional[Resume]:
        return Resume.from_row(self._one("SELECT * FROM resumes WHERE id = ?", (resume_id,)))

    def list_resumes(self) -> List[Resume]:
        return [Resume.from_row(r) for r in self._query("SELECT * FROM resumes ORDER BY name")]  # type: ignore[misc]

    # ------------------------------------------------------------------ #
    # Applications
    # ------------------------------------------------------------------ #
    def create_application(self, job_id: int, status: AppState = AppState.DISCOVERED) -> Application:
        """Create an application row, or return the existing one for this job.

        The ``UNIQUE (job_id)`` constraint is the last line of defence against
        applying to the same posting twice.
        """
        existing = self.get_application_by_job(job_id)
        if existing:
            return existing
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO applications (job_id, status, updated_at) VALUES (?,?,?)",
                (job_id, status.value, utcnow()),
            )
            app_id = int(cur.lastrowid)
        return self.get_application(app_id)  # type: ignore[return-value]

    def get_application(self, app_id: int) -> Optional[Application]:
        return Application.from_row(self._one("SELECT * FROM applications WHERE id = ?", (app_id,)))

    def get_application_by_job(self, job_id: int) -> Optional[Application]:
        return Application.from_row(
            self._one("SELECT * FROM applications WHERE job_id = ?", (job_id,))
        )

    def list_applications(
        self, status: Optional[AppState | str] = None, limit: int = 50
    ) -> List[Application]:
        sql = "SELECT * FROM applications"
        params: List[Any] = []
        if status:
            sql += " WHERE status = ?"
            params.append(status.value if isinstance(status, AppState) else status)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)
        return [Application.from_row(r) for r in self._query(sql, params)]  # type: ignore[misc]

    def list_applications_in_states(self, states: Iterable[AppState]) -> List[Application]:
        values = [s.value for s in states]
        if not values:
            return []
        placeholders = ",".join("?" * len(values))
        return [
            Application.from_row(r)  # type: ignore[misc]
            for r in self._query(
                f"SELECT * FROM applications WHERE status IN ({placeholders})"
                " ORDER BY updated_at ASC",
                values,
            )
        ]

    def transition_application(
        self,
        app_id: int,
        target: AppState,
        *,
        note: Optional[str] = None,
        error: Optional[str] = None,
        force: bool = False,
    ) -> Application:
        """Move an application to ``target``, validating the transition.

        ``force=True`` is reserved for crash recovery, which must be able to
        park an ambiguous application in ``NEEDS_HUMAN_REVIEW`` regardless of
        where it was.
        """
        app = self.get_application(app_id)
        if app is None:
            raise ValueError(f"No application {app_id}")
        current = AppState(app.status)
        if not force:
            assert_transition(current, target)

        fields = {
            "status": target.value,
            "previous_status": current.value,
            "updated_at": utcnow(),
        }
        if target is AppState.APPLYING and not app.started_at:
            fields["started_at"] = utcnow()
        if target is AppState.SUBMITTED:
            fields["submitted_at"] = utcnow()
        if note:
            fields["notes"] = ((app.notes or "") + f"\n[{utcnow()}] {note}").strip()
        if error is not None:
            fields["last_error"] = error

        assignments = ", ".join(f"{k} = ?" for k in fields)
        with self.transaction() as conn:
            conn.execute(
                f"UPDATE applications SET {assignments} WHERE id = ?",
                [*fields.values(), app_id],
            )
        log.info("Application %s: %s -> %s", app_id, current.value, target.value)
        return self.get_application(app_id)  # type: ignore[return-value]

    def update_application(self, app_id: int, **fields: Any) -> Optional[Application]:
        if not fields:
            return self.get_application(app_id)
        if "form_snapshot" in fields and not isinstance(fields["form_snapshot"], str):
            fields["form_snapshot"] = json.dumps(fields["form_snapshot"], default=str)
        fields["updated_at"] = utcnow()
        assignments = ", ".join(f"{k} = ?" for k in fields)
        with self.transaction() as conn:
            conn.execute(
                f"UPDATE applications SET {assignments} WHERE id = ?",
                [*fields.values(), app_id],
            )
        return self.get_application(app_id)

    def increment_attempt(self, app_id: int) -> int:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE applications SET attempt_count = attempt_count + 1, updated_at = ?"
                " WHERE id = ?",
                (utcnow(), app_id),
            )
        app = self.get_application(app_id)
        return app.attempt_count if app else 0

    def applications_submitted_today(self) -> int:
        today = datetime.now().strftime("%Y-%m-%d")
        row = self._one(
            "SELECT COUNT(*) AS n FROM applications"
            " WHERE status = ? AND submitted_at LIKE ?",
            (AppState.SUBMITTED.value, f"{today}%"),
        )
        return int(row["n"]) if row else 0

    def applications_submitted_since(self, since: datetime) -> int:
        row = self._one(
            "SELECT COUNT(*) AS n FROM applications WHERE status = ? AND submitted_at >= ?",
            (AppState.SUBMITTED.value, since.strftime("%Y-%m-%d %H:%M:%S")),
        )
        return int(row["n"]) if row else 0

    # ------------------------------------------------------------------ #
    # Cover letters
    # ------------------------------------------------------------------ #
    def save_cover_letter(self, letter: CoverLetter) -> CoverLetter:
        with self.transaction() as conn:
            cur = conn.execute(
                """INSERT INTO cover_letters (application_id, job_id, file_path,
                   pdf_path, body, model, created_at, audit_passed, audit_notes)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (letter.application_id, letter.job_id, letter.file_path,
                 letter.pdf_path, letter.body, letter.model, utcnow(),
                 letter.audit_passed, letter.audit_notes),
            )
            letter_id = int(cur.lastrowid)
        return self.get_cover_letter(letter_id)  # type: ignore[return-value]

    def get_cover_letter(self, letter_id: int) -> Optional[CoverLetter]:
        return CoverLetter.from_row(
            self._one("SELECT * FROM cover_letters WHERE id = ?", (letter_id,))
        )

    # ------------------------------------------------------------------ #
    # Candidate answers (verified knowledge)
    # ------------------------------------------------------------------ #
    def add_candidate_answer(
        self,
        question: str,
        answer: str,
        *,
        category: Optional[str] = None,
        source: str = "human",
        is_sensitive: bool = False,
        allow_conflict: bool = False,
    ) -> CandidateAnswer:
        """Store a verified answer.

        Never overwrites silently: if a different answer already exists for the
        same normalized question, this raises unless ``allow_conflict`` is set.
        """
        norm = normalize_question(question)
        existing = self.find_candidate_answer(norm)
        if existing and existing.answer.strip().lower() != answer.strip().lower():
            if not allow_conflict:
                raise ValueError(
                    f"Conflicting answer for '{question}'. "
                    f"Stored: '{existing.answer}' / New: '{answer}'. "
                    "Resolve explicitly before overwriting."
                )
            with self.transaction() as conn:
                conn.execute(
                    "UPDATE candidate_answers SET answer = ?, date_updated = ? WHERE id = ?",
                    (answer, utcnow(), existing.id),
                )
            return self.find_candidate_answer(norm)  # type: ignore[return-value]
        if existing:
            return existing

        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO candidate_answers (question, normalized_question, answer,
                   category, source, verified, is_sensitive, date_added)
                   VALUES (?,?,?,?,?,1,?,?)""",
                (question, norm, answer, category, source, int(is_sensitive), utcnow()),
            )
        return self.find_candidate_answer(norm)  # type: ignore[return-value]

    def find_candidate_answer(self, normalized: str) -> Optional[CandidateAnswer]:
        return CandidateAnswer.from_row(
            self._one(
                "SELECT * FROM candidate_answers WHERE normalized_question = ?"
                " AND superseded_by IS NULL ORDER BY id DESC LIMIT 1",
                (normalized,),
            )
        )

    def list_candidate_answers(self) -> List[CandidateAnswer]:
        return [
            CandidateAnswer.from_row(r)  # type: ignore[misc]
            for r in self._query(
                "SELECT * FROM candidate_answers WHERE superseded_by IS NULL ORDER BY category, id"
            )
        ]

    # ------------------------------------------------------------------ #
    # Application questions
    # ------------------------------------------------------------------ #
    def record_question(self, q: ApplicationQuestion) -> ApplicationQuestion:
        options = q.options if isinstance(q.options, str) else json.dumps(q.options or [])
        with self.transaction() as conn:
            cur = conn.execute(
                """INSERT INTO application_questions (application_id, question,
                   normalized_question, field_selector, field_type, options, answer,
                   answer_source, confidence, is_sensitive, answered_at, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (q.application_id, q.question, q.normalized_question or normalize_question(q.question),
                 q.field_selector, q.field_type, options, q.answer, q.answer_source,
                 q.confidence, q.is_sensitive, q.answered_at, utcnow()),
            )
            qid = int(cur.lastrowid)
        return ApplicationQuestion.from_row(
            self._one("SELECT * FROM application_questions WHERE id = ?", (qid,))
        )  # type: ignore[return-value]

    def answer_question(self, question_id: int, answer: str, source: str, confidence: float) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE application_questions SET answer = ?, answer_source = ?,"
                " confidence = ?, answered_at = ? WHERE id = ?",
                (answer, source, confidence, utcnow(), question_id),
            )

    def list_questions(self, app_id: int) -> List[ApplicationQuestion]:
        return [
            ApplicationQuestion.from_row(r)  # type: ignore[misc]
            for r in self._query(
                "SELECT * FROM application_questions WHERE application_id = ? ORDER BY id",
                (app_id,),
            )
        ]

    # ------------------------------------------------------------------ #
    # Human requests
    # ------------------------------------------------------------------ #
    def next_request_uid(self) -> str:
        """Allocate the next ``Q-YYYY-NNNNN`` identifier."""
        year = datetime.now().year
        row = self._one(
            "SELECT COUNT(*) AS n FROM human_requests WHERE request_uid LIKE ?",
            (f"Q-{year}-%",),
        )
        seq = (int(row["n"]) if row else 0) + 1
        # Collisions are possible if rows were deleted; walk forward until free.
        while self.get_human_request(f"Q-{year}-{seq:05d}"):
            seq += 1
        return f"Q-{year}-{seq:05d}"

    def create_human_request(
        self,
        question: str,
        *,
        application_id: Optional[int] = None,
        question_id: Optional[int] = None,
        reason: str = "",
        options: Optional[List[str]] = None,
        expires_in_hours: int = 72,
    ) -> HumanRequest:
        uid = self.next_request_uid()
        expires = (datetime.now() + timedelta(hours=expires_in_hours)).strftime("%Y-%m-%d %H:%M:%S")
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO human_requests (request_uid, application_id, question_id,
                   question, reason, suggested_options, status, created_at, expires_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (uid, application_id, question_id, question, reason,
                 json.dumps(options or []), HumanRequestStatus.PENDING.value,
                 utcnow(), expires),
            )
        return self.get_human_request(uid)  # type: ignore[return-value]

    def get_human_request(self, uid: str) -> Optional[HumanRequest]:
        return HumanRequest.from_row(
            self._one("SELECT * FROM human_requests WHERE request_uid = ?", (uid,))
        )

    def get_human_request_by_id(self, request_id: int) -> Optional[HumanRequest]:
        return HumanRequest.from_row(
            self._one("SELECT * FROM human_requests WHERE id = ?", (request_id,))
        )

    def human_requests(self, application_id: Optional[int] = None) -> List[HumanRequest]:
        """Every question asked for an application, answered or not.

        Distinguishes "this application asked nothing" from "its questions are
        all answered" - the queue needs that difference, because resuming an
        application that never asked anything re-runs it forever.
        """
        sql = "SELECT * FROM human_requests"
        params: List[Any] = []
        if application_id is not None:
            sql += " WHERE application_id = ?"
            params.append(application_id)
        sql += " ORDER BY created_at ASC"
        return [HumanRequest.from_row(r) for r in self._query(sql, params)]  # type: ignore[misc]

    def pending_human_requests(self, application_id: Optional[int] = None) -> List[HumanRequest]:
        sql = "SELECT * FROM human_requests WHERE status = ?"
        params: List[Any] = [HumanRequestStatus.PENDING.value]
        if application_id is not None:
            sql += " AND application_id = ?"
            params.append(application_id)
        sql += " ORDER BY created_at ASC"
        return [HumanRequest.from_row(r) for r in self._query(sql, params)]  # type: ignore[misc]

    def answer_human_request(self, uid: str, answer: str) -> Optional[HumanRequest]:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE human_requests SET answer = ?, status = ?, answered_at = ?"
                " WHERE request_uid = ? AND status = ?",
                (answer, HumanRequestStatus.ANSWERED.value, utcnow(), uid,
                 HumanRequestStatus.PENDING.value),
            )
        return self.get_human_request(uid)

    def expire_stale_requests(self) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE human_requests SET status = ? WHERE status = ? AND expires_at < ?",
                (HumanRequestStatus.EXPIRED.value, HumanRequestStatus.PENDING.value, utcnow()),
            )
            return cur.rowcount or 0

    # ------------------------------------------------------------------ #
    # Events
    # ------------------------------------------------------------------ #
    def record_event(
        self,
        event_type: str,
        message: str = "",
        *,
        application_id: Optional[int] = None,
        job_id: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO agent_events (timestamp, type, application_id, job_id,
                   message, metadata) VALUES (?,?,?,?,?,?)""",
                (utcnow(), event_type, application_id, job_id, message,
                 json.dumps(metadata or {}, default=str)),
            )

    def recent_events(self, limit: int = 50, event_type: Optional[str] = None) -> List[AgentEvent]:
        sql = "SELECT * FROM agent_events"
        params: List[Any] = []
        if event_type:
            sql += " WHERE type = ?"
            params.append(event_type)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return [AgentEvent.from_row(r) for r in self._query(sql, params)]  # type: ignore[misc]

    # ------------------------------------------------------------------ #
    # Key/value runtime state
    # ------------------------------------------------------------------ #
    def set_state(self, key: str, value: Any) -> None:
        payload = value if isinstance(value, str) else json.dumps(value, default=str)
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO agent_state (key, value, updated_at) VALUES (?,?,?)"
                " ON CONFLICT (key) DO UPDATE SET value=excluded.value,"
                " updated_at=excluded.updated_at",
                (key, payload, utcnow()),
            )

    def get_state(self, key: str, default: Any = None) -> Any:
        row = self._one("SELECT value FROM agent_state WHERE key = ?", (key,))
        if row is None:
            return default
        raw = row["value"]
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return raw

    # ------------------------------------------------------------------ #
    # Reporting
    # ------------------------------------------------------------------ #
    def stats(self) -> Dict[str, Any]:
        """Counts used by ``/status``, the dashboard and the daily summary."""

        def count(sql: str, params: Sequence[Any] = ()) -> int:
            row = self._one(sql, params)
            return int(row["n"]) if row else 0

        by_state: Dict[str, int] = {}
        for row in self._query("SELECT status, COUNT(*) AS n FROM applications GROUP BY status"):
            by_state[row["status"]] = int(row["n"])

        top = self.top_jobs(limit=1)
        return {
            "jobs_discovered": count("SELECT COUNT(*) AS n FROM jobs"),
            "jobs_analyzed": count("SELECT COUNT(*) AS n FROM job_scores"),
            "jobs_qualified": count(
                "SELECT COUNT(*) AS n FROM jobs WHERE status = ?", (JobState.QUALIFIED.value,)
            ),
            "jobs_skipped": count(
                "SELECT COUNT(*) AS n FROM jobs WHERE status = ?", (JobState.SKIPPED.value,)
            ),
            "applications_total": count("SELECT COUNT(*) AS n FROM applications"),
            "applications_by_state": by_state,
            "applications_submitted": by_state.get(AppState.SUBMITTED.value, 0),
            "applications_submitted_today": self.applications_submitted_today(),
            "applications_waiting_user": by_state.get(AppState.WAITING_FOR_USER.value, 0),
            "applications_awaiting_approval": by_state.get(AppState.READY_FOR_APPROVAL.value, 0),
            "applications_applying": by_state.get(AppState.APPLYING.value, 0),
            "applications_failed": by_state.get(AppState.FAILED.value, 0),
            "captcha_blocked": by_state.get(AppState.CAPTCHA_REQUIRED.value, 0),
            "needs_review": by_state.get(AppState.NEEDS_HUMAN_REVIEW.value, 0),
            "pending_questions": count(
                "SELECT COUNT(*) AS n FROM human_requests WHERE status = ?",
                (HumanRequestStatus.PENDING.value,),
            ),
            "resumes": count("SELECT COUNT(*) AS n FROM resumes"),
            "verified_answers": count(
                "SELECT COUNT(*) AS n FROM candidate_answers WHERE superseded_by IS NULL"
            ),
            "average_match_score": (
                self._one("SELECT AVG(match_score) AS a FROM job_scores") or {"a": None}
            )["a"],
            "top_job": top[0].summary() if top else None,
            "top_score": top[0].match_score if top else None,
            "errors_24h": count(
                "SELECT COUNT(*) AS n FROM agent_events WHERE type LIKE '%ERROR%'"
                " AND timestamp >= ?",
                ((datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"),),
            ),
        }

    def daily_summary(self) -> Dict[str, Any]:
        """Counts scoped to today, for the 22:00 Telegram digest."""
        today = datetime.now().strftime("%Y-%m-%d")

        def count(sql: str, params: Sequence[Any] = ()) -> int:
            row = self._one(sql, params)
            return int(row["n"]) if row else 0

        top = self._one(
            "SELECT company, title, match_score FROM jobs WHERE date_found LIKE ?"
            " ORDER BY match_score DESC LIMIT 1",
            (f"{today}%",),
        )
        return {
            "date": today,
            "discovered": count("SELECT COUNT(*) AS n FROM jobs WHERE date_found LIKE ?", (f"{today}%",)),
            "analyzed": count("SELECT COUNT(*) AS n FROM job_scores WHERE scored_at LIKE ?", (f"{today}%",)),
            "qualified": count(
                "SELECT COUNT(*) AS n FROM jobs WHERE date_found LIKE ? AND status = ?",
                (f"{today}%", JobState.QUALIFIED.value),
            ),
            "prepared": count(
                "SELECT COUNT(*) AS n FROM applications WHERE updated_at LIKE ?"
                " AND status IN ('READY_FOR_APPROVAL','READY','SUBMITTED')",
                (f"{today}%",),
            ),
            "submitted": count(
                "SELECT COUNT(*) AS n FROM applications WHERE submitted_at LIKE ?", (f"{today}%",)
            ),
            "waiting": count(
                "SELECT COUNT(*) AS n FROM applications WHERE status IN"
                " ('WAITING_FOR_USER','READY_FOR_APPROVAL','CAPTCHA_REQUIRED','NEEDS_HUMAN_REVIEW')"
            ),
            "skipped": count(
                "SELECT COUNT(*) AS n FROM jobs WHERE date_found LIKE ? AND status = ?",
                (f"{today}%", JobState.SKIPPED.value),
            ),
            "errors": count(
                "SELECT COUNT(*) AS n FROM agent_events WHERE type LIKE '%ERROR%' AND timestamp LIKE ?",
                (f"{today}%",),
            ),
            "top_match": (
                f"{top['match_score']:.0f}% - {top['title']} - {top['company']}"
                if top and top["match_score"] is not None
                else None
            ),
        }


_db_singleton: Optional[Database] = None
_db_lock = threading.Lock()


def get_db(path: Optional[Path] = None) -> Database:
    """Process-wide :class:`Database`."""
    global _db_singleton
    with _db_lock:
        if _db_singleton is None:
            _db_singleton = Database(path)
        return _db_singleton


def reset_db_singleton() -> None:
    """Testing hook - drop the cached instance."""
    global _db_singleton
    with _db_lock:
        if _db_singleton is not None:
            _db_singleton.close()
        _db_singleton = None
