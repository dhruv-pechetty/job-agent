# Running the agent 24/7 on your Mac

Telegram is the remote control, not the engine. The agent process has to be
running for `/status`, `/search` or an approval tap to reach anything. This
sets it up as a background service that starts at login and restarts itself if
it crashes.

## Install

```bash
cd ~/job-agent && ./scripts/service.sh install
```

That writes a launchd agent to `~/Library/LaunchAgents/com.dhruv.jobagent.plist`,
starts it, and reports status. It refuses to install over a broken configuration
unless you confirm.

## Day to day

| Command | Does |
|---|---|
| `./scripts/service.sh status` | Running? What pid, how long, how much CPU |
| `./scripts/service.sh logs` | Follow the log live |
| `./scripts/service.sh restart` | After a config or code change |
| `./scripts/service.sh stop` | Stop until you start it again |
| `./scripts/service.sh uninstall` | Remove the service (data untouched) |

Everything else is Telegram: `/status`, `/search`, `/pending`, `/approve`,
`/pause`.

## Sleep — the thing that actually decides whether this is 24/7

The service runs under `caffeinate -is`, which prevents idle sleep and system
sleep on AC power without needing admin rights. That covers a desk Mac.

**Closing a MacBook lid sleeps it anyway.** `caffeinate` cannot override that.
Your options, best first:

1. **Keep the lid open**, plugged in. Screen can sleep; the machine will not.
2. **Clamshell mode** — an external display plus power keeps it awake with the
   lid shut.
3. **Disable lid sleep** (needs your password, so run it yourself):
   ```bash
   sudo pmset -b disablesleep 1
   ```
   Undo with `sudo pmset -b disablesleep 0`.

Check what your Mac is set to:

```bash
pmset -g | grep -E "sleep|disablesleep"
```

While asleep the agent is simply paused. It does not lose state - the database
and the state machine survive - and it picks up where it left off on wake. You
just will not get Telegram replies during that window.

## Only one poller

Telegram allows exactly one process polling a bot token. If you run
`scripts/start.py` by hand while the service is up, one of them will fail with
a `Conflict` error. Use `./scripts/service.sh restart` instead of starting a
second copy.

## Logins

Because this runs on your Mac, `browser_profiles/` is already local - nothing to
copy anywhere. Sign in once with a visible browser:

```bash
cd ~/job-agent && .venv/bin/python scripts/setup_login.py
```

Sessions persist across restarts. When one expires the agent tells you on
Telegram rather than guessing.

## If it will not start

```bash
./scripts/service.sh status
tail -50 logs/service.err.log
.venv/bin/python scripts/initialize.py
```

The usual causes are a missing `.env` value, no resume in `candidate/resumes/`,
or exhausted Anthropic credit.

## Moving to a real server later

Nothing here is a dead end. `docker-compose.yml` is already written; on a VPS
it is `docker compose up -d` plus copying `.env`, `candidate/` and
`browser_profiles/` across. The only real change is that logins have to be done
locally and rsynced up, since a server has no screen.
