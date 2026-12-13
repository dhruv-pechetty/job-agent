# Job Agent

An autonomous job-search and application agent. It finds jobs, scores them
against your actual qualifications, fills applications in a real browser, asks
you over Telegram whenever it does not know something, and submits only when
you say so.

It is built around one principle: **the goal is not to maximise applications.**
It is to find the best legitimate jobs, make the strongest truthful case for
you, automate the repetitive parts, and bother you only when it genuinely has
to.

---

## What it will not do

These are enforced in code and covered by tests.

| It will never | What happens instead |
|---|---|
| Invent a skill, employer, project, metric, date or credential | Anything not in your verified data is `UNKNOWN`, and `UNKNOWN` means it asks you |
| Solve or bypass a CAPTCHA | It stops, parks the application, and messages you |
| Type your password or create an account | You sign in yourself via `scripts/setup_login.py`; the session is reused |
| Assume a submission worked because the click didn't error | It requires a confirmation page, message or ID — otherwise it asks you to check |
| Re-click submit after a crash | Mid-submit applications go to human review, never back in the queue |
| Let a high match score override a missing hard requirement | A 98% match with a required PhD you don't have is still a no |
| Guess a sponsorship, immigration, criminal-history or demographic answer | Only your exact verified answer is used; otherwise it asks |
| Change an answer to make you look eligible | Your stored answer is used even when it disqualifies you |

---

## How it works

```
  discovery ──► scoring ──► resume choice ──► cover letter ──► form filling
                  │                                                 │
                  │ below threshold                                 │ doesn't know something
                  │ or hard fail                                    ▼
                  ▼                                        ask you on Telegram
               skipped                                              │
                                                                    ▼
                                          truthfulness audit ──► 14-rule gate
                                                                    │
                                                                    ▼
                                                       your approval ──► submit ──► verify
```

Every stage writes to SQLite, so the agent survives restarts mid-flight and
picks up exactly where it left off.

---

## Setup

### 1. Install

```bash
cd job-agent
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
```

### 2. Credentials

```bash
cp .env.example .env
```

Fill in `.env`:

| Variable | Where to get it |
|---|---|
| `ANTHROPIC_API_KEY` | https://console.anthropic.com → API Keys |
| `TELEGRAM_BOT_TOKEN` | Message [@BotFather](https://t.me/BotFather) → `/newbot` |
| `TELEGRAM_CHAT_ID` | Message [@userinfobot](https://t.me/userinfobot) → it replies with your ID |

`.env` is gitignored. Never commit it.

### 3. Your resumes

Drop them in `candidate/resumes/`. Several is better than one — the agent picks
the best fit per job and records why.

```
candidate/resumes/
  ai_ml_resume.pdf
  data_science_resume.pdf
  business_analytics_resume.pdf
  software_engineering_resume.pdf
```

Text-based PDFs, not scans. A scanned image has no extractable text.

### 4. Your profile

Draft it from your resumes, then correct it:

```bash
python scripts/import_from_resume.py          # writes candidate/*.draft.json
# review the drafts, fix anything wrong
python scripts/import_from_resume.py --apply
```

Then fill in by hand the two things a resume cannot establish:

- **`candidate/work_authorization.json`** — citizenship, visa status, whether
  you need sponsorship now and in future. The agent refuses to guess any of it.
- **`candidate/preferences.json`** — target roles, locations, remote
  preference, salary range, earliest start date, relocation.

Use the literal string `UNKNOWN` for anything you are unsure of. `UNKNOWN` is
safe; a wrong guess on a form is not.

### 5. Common application answers

```bash
python scripts/add_answer.py --seed     # shows the standard questions
python scripts/add_answer.py "Are you legally authorized to work in the United States?" "Yes"
python scripts/add_answer.py "Will you now or in the future require sponsorship?" "Yes"
```

Every answer you store here is one fewer Telegram interruption later.
Conflicting answers are never overwritten silently.

### 6. Site logins (optional)

For LinkedIn, Handshake and anything behind a login:

```bash
python scripts/setup_login.py --site linkedin
```

A real browser opens. You sign in. The session persists in
`browser_profiles/` — keep that directory private, it holds live cookies.

### 7. Verify

```bash
python scripts/initialize.py
```

This checks everything and tells you exactly what is missing. It does not
search, apply, or submit.

---

## Running

```bash
python scripts/start.py
```

The agent starts, connects to Telegram, and **waits**. Starting the process is
not authorisation to apply anywhere.

Send this in Telegram to begin:

```
START JOB SEARCH
```

### The loop you'll actually experience

1. The agent finds and scores jobs. Anything ≥85% gets a notification.
2. It picks a resume, writes a cover letter, opens the application, fills it.
3. It hits a question it can't answer truthfully:

   ```
   APPLICATION NEEDS YOUR INPUT

   Company:     Globex
   Position:    AI Engineer Intern
   Match Score: 91%

   Question:
   Will you now or in the future require sponsorship?

   Why I need your input:
   This is a sponsorship question and there is no verified answer on file.
   I never infer answers in this category.

   QUESTION_ID: Q-2026-00042
   ```

4. You reply — either `/answer Q-2026-00042 Yes` or just reply to the message.
   The application resumes automatically.
5. When it's ready, you get the full review with `APPROVE & SUBMIT` / `SKIP` /
   `REVIEW` buttons.
6. On approval it submits, verifies the confirmation, and records it.

Multiple applications run at once. One waiting on you never blocks the others.

---

## Telegram commands

| Command | Does |
|---|---|
| `/start` | Status and safety settings |
| `/status` | Live counts across the whole pipeline |
| `/jobs` | Recent qualified jobs |
| `/top` | Highest-scoring matches |
| `/applications` | Recent applications and their states |
| `/pending` | Everything waiting on you |
| `/pause` `/resume` | Hold or continue starting new applications |
| `/stop` | Stop workers safely after the current step |
| `/search [terms]` | Run a search now |
| `/threshold <n>` | Change the minimum match score |
| `/answer <QID> <text>` | Answer a question |
| `/approve <id>` `/reject <id>` | Decide on an application |
| `/submitted <id>` | Confirm an unconfirmed submission did go through |
| `/resume_app <id>` | Resume after you cleared a CAPTCHA |
| `/help` | Full list |

---

## Modes

Three switches, in `.env`. They form a ladder — each one has to be relaxed
before the next matters.

| Mode | `TEST_MODE` | `AUTO_SUBMIT` | `REQUIRE_APPROVAL` | Behaviour |
|---|---|---|---|---|
| **Test** (default) | `true` | `false` | `true` | Searches, scores, writes letters, fills forms. **Never submits.** |
| **Production** (recommended) | `false` | `false` | `true` | Everything above, plus submits — but only after you press APPROVE. |
| **Autonomous** | `false` | `true` | `false` | Submits by itself, but only when all 14 rules below pass. |

Run in Test mode until you've watched it fill a few applications and you trust
what it does.

### The 14 autonomous-submission rules

Even with `AUTO_SUBMIT=true`, every one of these must hold or it waits for you:

1. Match score ≥ threshold  2. No hard requirement failure  3. No unanswered
questions  4. Work authorization verified  5. Truthfulness audit passed
6. Resume selected  7. Cover letter generated if required  8. All required
fields filled  9. Not already applied  10. Job still active  11. Matches your
preferences  12. No CAPTCHA  13. No validation errors  14. No contradictions

Plus the daily cap. See `agent/submission_rules.py`.

---

## Scoring

Each job gets 0–100 across eight weighted dimensions:

| Dimension | Weight |
|---|---|
| Technical skills | 25% |
| Experience | 20% |
| Role alignment | 20% |
| Education | 10% |
| Project alignment | 10% |
| Location / preferences | 5% |
| Work authorization | 5% |
| Other qualifications | 5% |

| Score | Meaning |
|---|---|
| 90–100 | Excellent |
| 85–89 | Very strong |
| 75–84 | Good |
| < 75 | Skipped |

Claude does the qualitative scoring. The **hard-requirement check is plain
Python**, deliberately — so a persuasive job description cannot talk the agent
into applying to something you don't qualify for.

---

## Job sources

| Source | Type | Login needed |
|---|---|---|
| Greenhouse | Public JSON API | No |
| Lever | Public JSON API | No |
| LinkedIn | Browser | Yes |
| Indeed | Browser | No |
| Handshake | Browser | Yes |
| Workday | Apply-side adapter only | Usually |

The API sources are the good ones — stable, polite, and they hand back the
employer's own application URL. Add companies to track:

```jsonc
// config/greenhouse_boards.json — token is the path in boards.greenhouse.io/<TOKEN>
{ "boards": ["anthropic", "databricks", "stripe"] }

// config/lever_companies.json — slug is the path in jobs.lever.co/<SLUG>
{ "companies": ["palantir", "ramp", "plaid"] }
```

If a site blocks automation, the agent stops and tells you. It does not try
harder.

---

## Monitoring

```bash
python scripts/dashboard.py --watch     # live pipeline view
python scripts/health_check.py          # exit 0 healthy / 1 degraded / 2 broken
tail -f logs/agent.log                  # human-readable log
tail -f logs/events.jsonl               # structured events
```

While the agent runs:

```bash
curl localhost:8787/health    # component status
curl localhost:8787/status    # full snapshot
curl localhost:8787/logs      # recent structured events
```

Bound to localhost. `/status` exposes application state — put auth in front of
it before exposing it more widely.

---

## Deployment (Linux VPS)

### 1. Server

```bash
sudo apt update && sudo apt upgrade -y
sudo adduser --disabled-password --gecos "" jobagent
sudo usermod -aG docker jobagent
```

### 2. Docker

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo systemctl enable --now docker
```

### 3. Deploy

```bash
sudo -u jobagent -i
git clone <your-repo> job-agent && cd job-agent
cp .env.example .env && nano .env      # add your keys
mkdir -p data logs cover_letters browser_profiles
```

Copy your resumes into `candidate/resumes/` and fill in `candidate/*.json`.

### 4. Sessions

Browser logins need a real screen, so establish them **on your laptop**:

```bash
python scripts/setup_login.py --site linkedin
```

then copy the profile up:

```bash
rsync -az browser_profiles/ jobagent@your-server:~/job-agent/browser_profiles/
```

That directory holds live session cookies. Treat it like a password: `chmod 700`,
never commit it, re-copy when sessions expire (the agent tells you when).

### 5. Validate and run

```bash
docker compose run --rm init         # same report as scripts/initialize.py
docker compose up -d                 # start
```

### Operations

```bash
docker compose logs -f agent         # follow logs
docker compose restart agent         # restart
docker compose down                  # stop
docker compose pull && docker compose up -d --build    # update
docker compose run --rm dashboard    # dashboard
docker compose ps                    # health status
```

Data lives in the mounted `./data`, `./logs`, `./cover_letters` and
`./browser_profiles` directories, so rebuilding the image loses nothing.

### Backups

```bash
sqlite3 data/job_agent.db ".backup 'backup-$(date +%F).db'"
```

Back up `data/` and `candidate/`. Do not back up `.env` anywhere public.

---

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `Playwright: NOT READY` | `playwright install chromium` |
| `Telegram: NOT CONNECTED` | Check `TELEGRAM_BOT_TOKEN`; message your bot once so the chat exists; confirm `TELEGRAM_CHAT_ID` with @userinfobot |
| `Claude: NOT CONNECTED` | Check `ANTHROPIC_API_KEY` and that the account has credit |
| Agent starts but finds nothing | You haven't sent `START JOB SEARCH` |
| Everything scores below threshold | Your profile is thin, or the threshold is high. Check `/top`, then `/threshold 70` |
| Constant Telegram questions | Store more answers: `python scripts/add_answer.py --seed` |
| "Session expired" for a source | Re-run `scripts/setup_login.py` for that site |
| Applications stuck in `CAPTCHA_REQUIRED` | Clear it yourself in the browser, then `/resume_app <id>` |
| Applications in `NEEDS_HUMAN_REVIEW` | A submit couldn't be confirmed. Check the employer's site/your email, then `/submitted <id>` or `/reject <id>` |
| Chromium crashes in Docker | Raise `shm_size` in `docker-compose.yml` |
| Two agents fighting over Telegram | Only one process can poll a bot token. Stop the other. |

Nothing submits in `TEST_MODE`. If you expected a submission and got none, that
is almost always why.

---

## Project layout

```
job-agent/
├── core/            config, logging + redaction, state machine, errors
├── database/        SQLite DAL, models, migrations
├── agent/           the brain
│   ├── candidate.py         verified knowledge base
│   ├── job_matcher.py       8-dimension scoring + hard-fail gate
│   ├── question_engine.py   answer, generate, or ask
│   ├── truthfulness.py      the fabrication audit
│   ├── submission_rules.py  the 14 rules
│   ├── application_agent.py the per-application driver
│   ├── orchestrator.py      queue and workers
│   └── sources/             job discovery connectors
├── browser/         Playwright, field discovery, detection, ATS adapters
├── telegram/        bot, handlers, notifications
├── scheduler/       timed searches and summaries
├── observability/   /health /status /logs
├── scripts/         initialize, start, dashboard, health_check, setup_login,
│                    add_answer, import_from_resume
├── candidate/       YOUR data (gitignored where sensitive)
└── tests/           242 tests, including browser-driven end-to-end
```

---

## Testing

```bash
pytest                      # everything
pytest -m 'not browser'     # fast, no Chromium
pytest -m browser           # end-to-end against a real form
```

---

## Privacy

Your information goes to exactly three places: the Anthropic API (for scoring
and writing), the job sites you apply to, and your own Telegram chat. Nowhere
else.

API keys, tokens, cookies and auth headers are redacted before anything is
written to a log. `.env`, the database, resumes, cover letters and browser
profiles are all gitignored.
