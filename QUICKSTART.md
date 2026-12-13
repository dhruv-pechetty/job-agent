# Quick reference

## First run, in order

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium

cp .env.example .env && nano .env       # 3 keys: Anthropic, bot token, chat id

cp /path/to/your/resumes/*.pdf candidate/resumes/

python scripts/import_from_resume.py    # draft profile from resumes
# review candidate/*.draft.json, fix anything wrong
python scripts/import_from_resume.py --apply

nano candidate/work_authorization.json  # fill by hand - never guessed
nano candidate/preferences.json         # fill by hand

python scripts/add_answer.py --seed     # see the standard questions
python scripts/add_answer.py "<question>" "<answer>"   # repeat

python scripts/setup_login.py --site linkedin   # optional
python scripts/initialize.py            # must be clean before starting
python scripts/start.py
```

Then in Telegram: `START JOB SEARCH`

## Daily use

| You want to | Do |
|---|---|
| See what's happening | `/status` or `python scripts/dashboard.py --watch` |
| See the best jobs | `/top` |
| Deal with what's blocked | `/pending` |
| Answer a question | `/answer Q-2026-00042 Yes` (or just reply to the message) |
| Approve a submission | Tap `APPROVE & SUBMIT`, or `/approve 12` |
| See everything before approving | Tap `REVIEW` |
| Stop new applications | `/pause` |
| Be pickier | `/threshold 85` |
| Stop everything | `/stop` |

## Turning on real submissions

In `.env`:

```
TEST_MODE=false
AUTO_SUBMIT=false
REQUIRE_APPROVAL=true
```

Restart. Now `APPROVE & SUBMIT` actually submits. This is the recommended
production setting — leave `AUTO_SUBMIT=false` until you have watched it work.

## Where things live

| What | Where |
|---|---|
| Your data | `candidate/` |
| Settings | `config/settings.json`, `.env` |
| Companies to track | `config/greenhouse_boards.json`, `config/lever_companies.json` |
| Database | `job_agent.db` |
| Cover letters | `cover_letters/` |
| Logs | `logs/agent.log`, `logs/events.jsonl` |
| Browser sessions | `browser_profiles/` (private — live cookies) |
