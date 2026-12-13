"""Configuration loading.

Precedence (highest wins):

1. Environment variables / ``.env``
2. ``config/settings.json``
3. Built-in defaults

Secrets live *only* in the environment. ``settings.json`` is safe to commit;
``.env`` is not, and is gitignored.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parent.parent

CONFIG_DIR = PROJECT_ROOT / "config"
CANDIDATE_DIR = PROJECT_ROOT / "candidate"
RESUME_DIR = CANDIDATE_DIR / "resumes"
COVER_LETTER_DIR = PROJECT_ROOT / "cover_letters"
LOG_DIR = PROJECT_ROOT / "logs"
BROWSER_PROFILE_DIR = PROJECT_ROOT / "browser_profiles"

SETTINGS_PATH = CONFIG_DIR / "settings.json"
JOB_SOURCES_PATH = CONFIG_DIR / "job_sources.json"


def _load_dotenv() -> None:
    """Load ``.env`` into ``os.environ`` without clobbering real env vars."""
    env_path = PROJECT_ROOT / ".env"
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        # Real environment variables win over the file.
        os.environ.setdefault(key, value)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


DEFAULT_MATCH_WEIGHTS: Dict[str, float] = {
    "technical_skills": 0.25,
    "experience": 0.20,
    "role_alignment": 0.20,
    "education": 0.10,
    "project_alignment": 0.10,
    "location_preferences": 0.05,
    "work_authorization": 0.05,
    "other_qualifications": 0.05,
}


@dataclass
class Settings:
    """Resolved runtime configuration."""

    # --- safety switches ------------------------------------------------
    test_mode: bool = True
    auto_submit: bool = False
    require_approval: bool = True

    # --- matching -------------------------------------------------------
    min_match_score: int = 75
    match_weights: Dict[str, float] = field(default_factory=lambda: dict(DEFAULT_MATCH_WEIGHTS))

    # --- throughput -----------------------------------------------------
    max_daily_applications: int = 25
    max_concurrent_applications: int = 3
    retry_limit: int = 3
    retry_delay_seconds: int = 60
    min_delay_between_applications_seconds: int = 30
    max_applications_per_hour: int = 5

    # --- preferences (mirrors of settings.json) -------------------------
    target_roles: List[str] = field(default_factory=list)
    preferred_locations: List[str] = field(default_factory=list)
    preferred_job_types: List[str] = field(default_factory=list)
    excluded_companies: List[str] = field(default_factory=list)
    excluded_roles: List[str] = field(default_factory=list)
    excluded_industries: List[str] = field(default_factory=list)

    # --- schedule -------------------------------------------------------
    job_search_schedule: Dict[str, str] = field(default_factory=dict)

    # --- credentials (env only) ----------------------------------------
    anthropic_api_key: str = ""
    #: Seconds to hold a tab open on a login page for the user to sign in
    #: during discovery. Ignored in headless mode - see the orchestrator.
    login_grace_seconds: int = 180
    claude_model: str = "claude-opus-5"
    #: Scoring is structured extraction against fixed criteria, not open
    #: reasoning, so it runs on a cheaper model. Cover letters and free-text
    #: answers stay on ``claude_model``, where quality is visible to a reader.
    scoring_model: str = "claude-sonnet-5"
    #: Effort for scoring only. "low" is ample for filling in a fixed rubric.
    scoring_effort: str = "low"
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    # --- infrastructure -------------------------------------------------
    database_path: Path = PROJECT_ROOT / "job_agent.db"
    log_level: str = "INFO"
    log_file: Path = LOG_DIR / "agent.log"
    browser_headless: bool = False
    browser_timeout_ms: int = 30000
    browser_profile_dir: Path = BROWSER_PROFILE_DIR
    health_port: int = 8787

    # --- raw json for anything not promoted to a field ------------------
    raw: Dict[str, Any] = field(default_factory=dict)

    # ------------------------------------------------------------------ #
    @property
    def can_ever_submit(self) -> bool:
        """Submission is impossible in test mode, full stop."""
        return not self.test_mode

    def describe_safety(self) -> str:
        if self.test_mode:
            return "TEST_MODE - the agent will fill applications but never submit."
        if self.auto_submit:
            return "PRODUCTION - auto-submit enabled (all autonomous rules must pass)."
        return "PRODUCTION - every submission requires your Telegram approval."


def _read_json(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:  # pragma: no cover - operator error
        raise ValueError(f"{path} is not valid JSON: {exc}") from exc


def load_settings() -> Settings:
    """Build a :class:`Settings` from ``settings.json`` overlaid with the env."""
    _load_dotenv()
    data = _read_json(SETTINGS_PATH)
    queue = data.get("application_queue", {})
    limits = data.get("rate_limits", {})

    db_url = os.environ.get("DATABASE_URL", "")
    if db_url.startswith("sqlite:///"):
        db_path = Path(db_url[len("sqlite:///") :])
        if not db_path.is_absolute():
            db_path = PROJECT_ROOT / db_path
    else:
        db_path = PROJECT_ROOT / "job_agent.db"

    log_file = os.environ.get("LOG_FILE", "logs/agent.log")
    log_path = Path(log_file)
    if not log_path.is_absolute():
        log_path = PROJECT_ROOT / log_path

    # The candidate's own preferences file, if present.
    prefs: Dict[str, Any] = {}
    prefs_path = PROJECT_ROOT / "candidate" / "preferences.json"
    if prefs_path.exists():
        try:
            prefs = json.loads(prefs_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            prefs = {}

    weights = dict(DEFAULT_MATCH_WEIGHTS)
    weights.update(data.get("match_weights", {}))

    return Settings(
        test_mode=_env_bool("TEST_MODE", data.get("test_mode", True)),
        auto_submit=_env_bool("AUTO_SUBMIT", data.get("auto_submit", False)),
        require_approval=_env_bool("REQUIRE_APPROVAL", data.get("require_approval", True)),
        min_match_score=_env_int("MIN_MATCH_SCORE", data.get("min_match_score", 75)),
        match_weights=weights,
        max_daily_applications=_env_int(
            "MAX_DAILY_APPLICATIONS", data.get("max_daily_applications", 25)
        ),
        max_concurrent_applications=int(queue.get("max_concurrent", 3)),
        retry_limit=int(queue.get("retry_limit", 3)),
        retry_delay_seconds=int(queue.get("retry_delay_seconds", 60)),
        min_delay_between_applications_seconds=int(
            limits.get("min_delay_between_applications_seconds", 30)
        ),
        max_applications_per_hour=int(limits.get("max_applications_per_hour", 5)),
        # candidate/preferences.json is the candidate's own file and wins for
        # these. Previously the matcher read config/settings.json, which had an
        # empty excluded_roles, so every "Senior Staff Software Engineer" got a
        # full paid Claude scoring before being rejected - while job discovery
        # read preferences.json and used the fuller target list. Two sources of
        # truth, silently disagreeing.
        target_roles=list(prefs.get("target_roles") or data.get("target_roles", [])),
        preferred_locations=list(
            prefs.get("preferred_locations") or data.get("preferred_locations", [])
        ),
        preferred_job_types=list(data.get("preferred_job_types", [])),
        excluded_companies=list(
            prefs.get("excluded_companies") or data.get("excluded_companies", [])
        ),
        excluded_roles=list(prefs.get("excluded_roles") or data.get("excluded_roles", [])),
        excluded_industries=list(data.get("excluded_industries", [])),
        job_search_schedule=dict(data.get("job_search_schedule", {})),
        anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
        login_grace_seconds=_env_int("LOGIN_GRACE_SECONDS",
                                    data.get("login_grace_seconds", 180)),
        claude_model=os.environ.get("CLAUDE_MODEL", "claude-opus-5"),
        scoring_model=os.environ.get("CLAUDE_SCORING_MODEL", "claude-sonnet-5"),
        scoring_effort=os.environ.get("CLAUDE_SCORING_EFFORT", "low"),
        telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", ""),
        database_path=db_path,
        log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        log_file=log_path,
        browser_headless=_env_bool("BROWSER_HEADLESS", data.get("browser_headless", False)),
        browser_timeout_ms=_env_int("BROWSER_TIMEOUT", 30000),
        browser_profile_dir=Path(
            os.environ.get("BROWSER_PROFILE_DIR", str(BROWSER_PROFILE_DIR))
        ),
        health_port=_env_int("HEALTH_PORT", 8787),
        raw=data,
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide cached settings."""
    return load_settings()


def reload_settings() -> Settings:
    """Drop the cache and re-read from disk (used by ``/threshold`` etc.)."""
    get_settings.cache_clear()
    return get_settings()


def save_settings_field(key: str, value: Any) -> None:
    """Persist a single key into ``config/settings.json`` and reload."""
    data = _read_json(SETTINGS_PATH)
    data[key] = value
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_PATH.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    reload_settings()


def load_job_sources() -> List[Dict[str, Any]]:
    """Return the enabled entries from ``config/job_sources.json``."""
    data = _read_json(JOB_SOURCES_PATH)
    return [s for s in data.get("sources", []) if s.get("enabled", True)]


def ensure_directories() -> None:
    """Create the runtime directories the agent writes into."""
    for path in (COVER_LETTER_DIR, LOG_DIR, RESUME_DIR, BROWSER_PROFILE_DIR):
        path.mkdir(parents=True, exist_ok=True)
