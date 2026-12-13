-- Initial schema for the autonomous job application agent.
-- Applied by database/database.py at startup; safe to run repeatedly.

CREATE TABLE IF NOT EXISTS jobs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    company           TEXT    NOT NULL,
    title             TEXT    NOT NULL,
    location          TEXT,
    url               TEXT    NOT NULL,
    apply_url         TEXT,
    source            TEXT    NOT NULL,
    external_job_id   TEXT,
    requisition_id    TEXT,
    description       TEXT,
    employment_type   TEXT,
    remote_type       TEXT,
    salary_text       TEXT,
    posted_date       TEXT,
    deadline          TEXT,
    date_found        TEXT    NOT NULL,
    last_seen         TEXT,
    match_score       REAL,
    status            TEXT    NOT NULL DEFAULT 'DISCOVERED',
    dedupe_key        TEXT    NOT NULL,
    is_active         INTEGER NOT NULL DEFAULT 1,
    UNIQUE (dedupe_key)
);

CREATE INDEX IF NOT EXISTS idx_jobs_status      ON jobs (status);
CREATE INDEX IF NOT EXISTS idx_jobs_score       ON jobs (match_score DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_company     ON jobs (company);
CREATE INDEX IF NOT EXISTS idx_jobs_found       ON jobs (date_found DESC);

-- Per-dimension scores from the matching engine, one row per job.
CREATE TABLE IF NOT EXISTS job_scores (
    job_id              INTEGER PRIMARY KEY REFERENCES jobs (id) ON DELETE CASCADE,
    match_score         REAL NOT NULL,
    technical_score     REAL,
    experience_score    REAL,
    role_score          REAL,
    education_score     REAL,
    project_score       REAL,
    location_score      REAL,
    authorization_score REAL,
    other_score         REAL,
    label               TEXT,
    reasoning           TEXT,
    hard_fails          TEXT,   -- JSON array
    unknowns            TEXT,   -- JSON array
    scored_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS resumes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL UNIQUE,
    file_path     TEXT NOT NULL,
    file_hash     TEXT,
    category      TEXT,
    extracted_text TEXT,
    metadata      TEXT,          -- JSON: skills, titles, keywords
    page_count    INTEGER,
    added_at      TEXT NOT NULL,
    updated_at    TEXT
);

CREATE TABLE IF NOT EXISTS cover_letters (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER REFERENCES applications (id) ON DELETE CASCADE,
    job_id         INTEGER REFERENCES jobs (id) ON DELETE CASCADE,
    file_path      TEXT,
    pdf_path       TEXT,
    body           TEXT NOT NULL,
    model          TEXT,
    created_at     TEXT NOT NULL,
    audit_passed   INTEGER NOT NULL DEFAULT 0,
    audit_notes    TEXT
);

CREATE TABLE IF NOT EXISTS applications (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id           INTEGER NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
    resume_id        INTEGER REFERENCES resumes (id),
    cover_letter_id  INTEGER REFERENCES cover_letters (id),
    status           TEXT    NOT NULL DEFAULT 'DISCOVERED',
    previous_status  TEXT,
    started_at       TEXT,
    submitted_at     TEXT,
    updated_at       TEXT    NOT NULL,
    confirmation_id  TEXT,
    confirmation_text TEXT,
    attempt_count    INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT,
    form_snapshot    TEXT,   -- JSON of filled field values, for the audit
    notes            TEXT,
    UNIQUE (job_id)
);

CREATE INDEX IF NOT EXISTS idx_apps_status ON applications (status);
CREATE INDEX IF NOT EXISTS idx_apps_job    ON applications (job_id);

-- Verified answers supplied by the human. Never auto-populated.
CREATE TABLE IF NOT EXISTS candidate_answers (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    question            TEXT NOT NULL,
    normalized_question TEXT NOT NULL,
    answer              TEXT NOT NULL,
    category            TEXT,
    source              TEXT NOT NULL DEFAULT 'human',
    verified            INTEGER NOT NULL DEFAULT 1,
    is_sensitive        INTEGER NOT NULL DEFAULT 0,
    date_added          TEXT NOT NULL,
    date_updated        TEXT,
    superseded_by       INTEGER REFERENCES candidate_answers (id)
);

CREATE INDEX IF NOT EXISTS idx_answers_norm ON candidate_answers (normalized_question);

-- Every question an application form asked us, and how it was answered.
CREATE TABLE IF NOT EXISTS application_questions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id    INTEGER NOT NULL REFERENCES applications (id) ON DELETE CASCADE,
    question          TEXT NOT NULL,
    normalized_question TEXT,
    field_selector    TEXT,
    field_type        TEXT,
    options           TEXT,        -- JSON array for selects/radios
    answer            TEXT,
    answer_source     TEXT,        -- verified_answer | profile | generated | human
    confidence        REAL,
    is_sensitive      INTEGER NOT NULL DEFAULT 0,
    answered_at       TEXT,
    created_at        TEXT NOT NULL
);

-- Questions escalated to the human over Telegram.
CREATE TABLE IF NOT EXISTS human_requests (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    request_uid    TEXT NOT NULL UNIQUE,   -- e.g. Q-2026-00042
    application_id INTEGER REFERENCES applications (id) ON DELETE CASCADE,
    question_id    INTEGER REFERENCES application_questions (id) ON DELETE SET NULL,
    question       TEXT NOT NULL,
    reason         TEXT,
    suggested_options TEXT,               -- JSON array
    status         TEXT NOT NULL DEFAULT 'PENDING',
    answer         TEXT,
    persist_answer INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL,
    answered_at    TEXT,
    expires_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_requests_status ON human_requests (status);

-- Append-only audit trail.
CREATE TABLE IF NOT EXISTS agent_events (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp      TEXT NOT NULL,
    type           TEXT NOT NULL,
    application_id INTEGER,
    job_id         INTEGER,
    message        TEXT,
    metadata       TEXT   -- JSON
);

CREATE INDEX IF NOT EXISTS idx_events_time ON agent_events (timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_events_type ON agent_events (type);

-- Small key/value store for agent runtime state (paused flag, counters...).
CREATE TABLE IF NOT EXISTS agent_state (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at TEXT NOT NULL
);
