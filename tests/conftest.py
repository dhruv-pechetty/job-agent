"""Shared fixtures.

Every test gets its own throwaway SQLite file, so tests never touch the real
``job_agent.db`` and can run in any order.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Set before importing anything from the project. get_logger() configures
# logging on first use and project modules call it at import time, so by the
# time a fixture runs the file handler is already bound to logs/agent.log.
# Without this, every pytest run writes fixture companies and fake question
# IDs into the log the real agent uses - which is the evidence of what it did
# on live applications.
os.environ["LOG_FILE"] = str(
    Path(tempfile.gettempdir()) / "job-agent-tests" / "test.log"
)
Path(os.environ["LOG_FILE"]).parent.mkdir(parents=True, exist_ok=True)

from agent.candidate import CandidateProfile  # noqa: E402
from core.config import Settings  # noqa: E402
from database.database import Database  # noqa: E402
from database.models import Job, Resume  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch) -> None:
    """Keep tests hermetic.

    Without this the suite reads whatever is in the developer's real ``.env``,
    so results depend on whether they happen to have credentials configured -
    a test that passes on a fresh clone and fails after setup is worse than no
    test. Credentials are cleared and the cached singletons dropped so every
    test starts from the same place.
    """
    for name in (
        "ANTHROPIC_API_KEY", "CLAUDE_MODEL",
        "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
        "TEST_MODE", "AUTO_SUBMIT", "REQUIRE_APPROVAL",
        "MIN_MATCH_SCORE", "MAX_DAILY_APPLICATIONS", "DATABASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)

    import agent.claude_client as claude_module
    import core.config as config_module
    import telegram.client as telegram_module

    # core.config._load_dotenv() would repopulate what we just deleted, so point
    # it at a path that does not exist for the duration of the test.
    monkeypatch.setattr(
        config_module, "PROJECT_ROOT",
        config_module.PROJECT_ROOT / "__no_dotenv__", raising=False,
    )
    config_module.get_settings.cache_clear()
    monkeypatch.setattr(claude_module, "_client_singleton", None, raising=False)
    monkeypatch.setattr(telegram_module, "_client_singleton", None, raising=False)
    yield
    config_module.get_settings.cache_clear()


@pytest.fixture
def db(tmp_path: Path) -> Database:
    """A fresh database per test."""
    return Database(tmp_path / "test.db")


@pytest.fixture
def settings() -> Settings:
    """Default settings with the safety switches in their shipped positions."""
    return Settings(
        test_mode=True,
        auto_submit=False,
        require_approval=True,
        min_match_score=75,
        max_daily_applications=25,
        target_roles=["AI Engineer", "Data Scientist", "Business Analyst"],
        preferred_locations=["United States", "Remote"],
    )


@pytest.fixture
def candidate() -> CandidateProfile:
    """A complete, internally consistent candidate.

    Deliberately an international student who needs future sponsorship - that
    is the case where the sponsorship gate has to work.
    """
    return CandidateProfile(
        profile={
            "full_name": "Jordan Rivera",
            "email": "jordan.rivera@example.edu",
            "phone": "+1-555-0142",
            "location": {"city": "Boston", "state": "MA", "country": "USA", "zip": "02115"},
            "linkedin_url": "https://linkedin.com/in/jordanrivera",
            "github_url": "https://github.com/jordanrivera",
            "professional_summary": "Graduate student in business analytics building ML systems.",
        },
        education={"degrees": [{
            "institution": "Northeastern University",
            "degree": "Master of Science",
            "field": "Business Analytics",
            "gpa": "3.8",
            "start_date": "2025-09",
            "graduation_expected": "2027-05",
            "relevant_coursework": ["Machine Learning", "Data Mining", "Statistics"],
        }]},
        experience={
            "positions": [{
                "title": "Data Analytics Intern",
                "company": "Meridian Systems",
                "start_date": "2025-06",
                "end_date": "2025-08",
                "highlights": [
                    "Built a Python pipeline that reduced manual reporting time by 30%",
                    "Created Tableau dashboards used by the operations team",
                ],
            }],
            "projects": [{
                "name": "Retrieval-augmented document assistant",
                "description": "RAG system over course materials",
                "technologies": ["Python", "LangChain", "FAISS"],
            }],
        },
        skills={
            "programming_languages": ["Python", "SQL", "R"],
            "ai_ml": ["scikit-learn", "PyTorch", "LangChain", "RAG"],
            "databases": ["PostgreSQL"],
            "tools": ["Tableau", "Git", "Excel"],
        },
        work_authorization={
            "citizenship": "India",
            "visa_status": "F-1",
            "authorized_to_work_us": "yes",
            "requires_sponsorship_now": "no",
            "requires_sponsorship_future": "yes",
        },
        preferences={
            "target_roles": ["AI Engineer", "Data Scientist"],
            "preferred_locations": ["Boston", "Remote"],
            "remote_preference": "hybrid",
            "job_type_preference": ["internship"],
            "earliest_start_date": "2026-06-01",
            "willing_to_relocate": "yes",
        },
    )


@pytest.fixture
def incomplete_candidate() -> CandidateProfile:
    """A candidate whose template has not been filled in."""
    return CandidateProfile(
        profile={"full_name": "UNKNOWN", "email": "UNKNOWN"},
        education={"degrees": []},
        experience={"positions": []},
        skills={},
        work_authorization={"authorized_to_work_us": "UNKNOWN"},
        preferences={},
    )


@pytest.fixture
def job() -> Job:
    """A clean, well-matched internship posting."""
    return Job(
        id=1,
        company="Globex",
        title="AI Engineer Intern",
        location="Boston, MA",
        url="https://boards.greenhouse.io/globex/jobs/4001",
        apply_url="https://boards.greenhouse.io/globex/jobs/4001",
        source="greenhouse",
        external_job_id="4001",
        description=(
            "Summer internship building LLM and RAG systems in Python. "
            "You will work with PyTorch and scikit-learn. Pursuing a Bachelor's "
            "or Master's degree in a quantitative field. No prior industry "
            "experience required."
        ),
        employment_type="Internship",
        date_found="2026-09-01 09:00:00",
        is_active=1,
    )


@pytest.fixture
def resumes() -> list[Resume]:
    """Four resumes with distinct focuses, as the spec describes."""
    def make(name: str, category: str, skills: list[str], titles: list[str]) -> Resume:
        return Resume(
            id=abs(hash(name)) % 10000,
            name=name,
            file_path=f"/tmp/{name}.pdf",
            category=category,
            extracted_text=" ".join(skills + titles),
            metadata=json.dumps({
                "skills": skills, "titles": titles, "category": category,
                "keywords": skills + titles,
            }),
        )

    return [
        make("ai_ml_resume", "ai_ml",
             ["python", "pytorch", "llm", "rag", "transformer", "nlp", "machine learning"],
             ["AI Engineer", "Machine Learning Engineer"]),
        make("data_science_resume", "data_science",
             ["python", "pandas", "statistics", "regression", "sql", "forecasting"],
             ["Data Scientist"]),
        make("business_analytics_resume", "business_analytics",
             ["tableau", "power bi", "excel", "sql", "dashboard"],
             ["Business Analyst", "Analytics Analyst"]),
        make("software_engineering_resume", "software_engineering",
             ["java", "react", "docker", "rest api", "kubernetes"],
             ["Software Engineer"]),
    ]


class FakeClaude:
    """A Claude stand-in. ``available`` is False unless a response is queued."""

    def __init__(self, json_response: dict | None = None, text_response: str = "") -> None:
        self.json_response = json_response
        self.text_response = text_response
        self.calls: list[str] = []

    @property
    def available(self) -> bool:
        return self.json_response is not None or bool(self.text_response)

    def complete_json(self, prompt: str, **kwargs) -> dict:
        self.calls.append(prompt)
        if self.json_response is None:
            raise RuntimeError("no JSON response queued")
        return self.json_response

    def complete(self, prompt: str, **kwargs):
        self.calls.append(prompt)

        class R:
            text = self.text_response
            model = "fake-model"
        return R()


@pytest.fixture
def fake_claude() -> type[FakeClaude]:
    return FakeClaude
