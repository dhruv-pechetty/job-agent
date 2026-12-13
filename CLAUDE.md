# CLAUDE.md

Guidance for Claude Code (and any other agent) working in this repository.

## What this project is

An autonomous job-search and application agent. It finds jobs, scores them
against a verified candidate profile, fills applications in a real browser,
asks the human anything it cannot answer truthfully, and submits only with
permission.

## The rules that are not negotiable

These are enforced in code, not just documented. Do not weaken them.

1. **Never fabricate candidate information.** Everything the agent asserts must
   trace to `candidate/*.json` or a human-supplied answer in
   `candidate_answers`. Anything else is `UNKNOWN`, and `UNKNOWN` means *ask*,
   never *guess*. Enforced in `agent/truthfulness.py` and `agent/candidate.py`.

2. **Never bypass a CAPTCHA or bot check.** Detection exists so the agent
   *stops*. `browser/detectors.py` finds them; `PlaywrightWorker.navigate`
   raises `CaptchaDetected`; the application parks in `CAPTCHA_REQUIRED` and
   the human is notified. There is no solving code and none should be added.

3. **Never log in on the user's behalf.** No credential entry, no account
   creation. `scripts/setup_login.py` opens a visible browser so the human
   signs in; the persistent profile keeps the session.

4. **Never assume a submission succeeded.** A click is not evidence.
   `verify_submission` requires a confirmation page/message/id. Anything else
   is `NEEDS_HUMAN_REVIEW`.

5. **Never retry a submit blindly.** After a crash, `SUBMITTING` goes to
   `NEEDS_HUMAN_REVIEW`, never back into the queue. See `StateManager.recover`.

6. **A high score never overrides a hard failure.** `check_hard_requirements`
   is deterministic Python, deliberately not a model call, so a persuasive job
   description cannot argue its way past it.

7. **Sensitive questions are never inferred.** Work authorization,
   sponsorship, criminal history, disability, veteran status, demographics,
   salary history, legal attestations. Only an exact verified answer is used;
   otherwise the agent asks. See `SENSITIVE_PATTERNS` in
   `agent/question_engine.py`.

8. **Secrets live in the environment only.** Never hard-code a key, token or
   chat id. `core/logging_setup.py` redacts anything key-shaped before it
   reaches disk.

## Architecture

```
core/          config, structured logging + redaction, state machine, errors
database/      SQLite DAL (raw SQL, dataclass rows) + migrations
agent/         candidate KB, Claude client, matching, questions, cover letters,
               resume ingest/selection, submission gate, truthfulness audit,
               the per-application engine, and the orchestrator
agent/sources/ job discovery connectors (API and browser-based)
browser/       Playwright manager, field discovery, page detection, ATS adapters
telegram/      Bot API client, notifications, command handlers, polling loop
scheduler/     time-based triggers
observability/ /health /status /logs
scripts/       operator entry points
```

Data flow: `job_finder` → `job_matcher` → `application_agent` → `browser`, with
`state_manager` mediating every human interaction and `database` as the single
source of truth.

## Conventions

- Python 3.11+, type hints throughout, `from __future__ import annotations`.
- Raw SQL in `database/database.py` only. Callers get dataclasses.
- Async everywhere that touches the network or a browser; sync for pure logic
  so it stays easy to test.
- Errors split into `TransientError` (safe to retry) and `PermanentError`
  (needs a human). The retry policy keys off that distinction — respect it.
- New state? Add it to `AppState` *and* `ALLOWED_TRANSITIONS`. Transitions are
  validated; an undeclared one raises.
- Comments explain *why*. The code already says what.

## Testing

```bash
pytest                      # everything
pytest -m 'not browser'     # fast, no Chromium
pytest -m browser           # end-to-end against tests/fixtures/
```

Browser-facing behaviour is tested against `tests/fixtures/mock_application.html`,
a realistic form with text inputs, selects, a radio group in a fieldset, file
uploads and a decoy "Save and Continue" button. Add cases there rather than
mocking Playwright.

Every safety rule above has a test. If you change one, the test should fail
first.

## Adding things

**A job source**: subclass `JobSource` in `agent/sources/`, implement
`search()`, register it in `agent/sources/__init__.py:REGISTRY`, add an entry to
`config/job_sources.json`. Prefer a documented public API over scraping —
Greenhouse and Lever both have one.

**An ATS adapter**: subclass `SiteAdapter` in `browser/site_adapters/`,
implement `matches()`, add it to `ADAPTERS`. Only override what genuinely
differs; field discovery and filling stay shared.

**A Telegram command**: add a handler to `telegram/handlers.py` and register it
in `SYNC_COMMANDS` or `ASYNC_COMMANDS`, then document it in `HELP_TEXT`.

## Safety switches

`TEST_MODE=true` is the default and beats everything else — the agent fills
forms and stops. `AUTO_SUBMIT=false` and `REQUIRE_APPROVAL=true` mean every
submission waits for a human. The fourteen autonomous rules in
`agent/submission_rules.py` only come into play once all three are relaxed.

Do not change those defaults.
