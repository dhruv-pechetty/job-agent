#!/usr/bin/env bash
# Manage the job agent as a macOS background service.
#
# The agent has to be running for Telegram to reach it - Telegram is the remote
# control, not the engine. This installs it as a launchd agent so it starts at
# login, restarts if it crashes, and keeps the Mac awake while it runs.
#
#   ./scripts/service.sh install     install and start
#   ./scripts/service.sh status      is it running?
#   ./scripts/service.sh logs        follow the log
#   ./scripts/service.sh restart
#   ./scripts/service.sh stop
#   ./scripts/service.sh uninstall

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LABEL="com.dhruv.jobagent"
PLIST_DEST="$HOME/Library/LaunchAgents/${LABEL}.plist"
TEMPLATE="$PROJECT_DIR/deploy/${LABEL}.plist.template"
VENV_PYTHON="$PROJECT_DIR/.venv/bin/python"

green() { printf "\033[32m%s\033[0m\n" "$1"; }
red()   { printf "\033[31m%s\033[0m\n" "$1"; }
warn()  { printf "\033[33m%s\033[0m\n" "$1"; }

require_venv() {
    if [[ ! -x "$VENV_PYTHON" ]]; then
        red "No virtualenv at $VENV_PYTHON"
        echo "Run:  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
        exit 1
    fi
}

preflight() {
    require_venv
    if [[ ! -f "$PROJECT_DIR/.env" ]]; then
        red "No .env - the agent cannot reach Telegram or Claude without it."
        exit 1
    fi
    # A service that boots into a broken configuration just crash-loops quietly.
    if ! "$VENV_PYTHON" "$PROJECT_DIR/scripts/initialize.py" --skip-browser --quiet 2>/dev/null; then
        warn "initialize.py reported problems. Install anyway? [y/N]"
        read -r reply
        [[ "$reply" =~ ^[Yy]$ ]] || exit 1
    fi
}

cmd_install() {
    preflight
    mkdir -p "$HOME/Library/LaunchAgents" "$PROJECT_DIR/logs"

    sed -e "s|__PROJECT_DIR__|$PROJECT_DIR|g" \
        -e "s|__VENV_PYTHON__|$VENV_PYTHON|g" \
        "$TEMPLATE" > "$PLIST_DEST"

    launchctl unload "$PLIST_DEST" 2>/dev/null || true
    launchctl load -w "$PLIST_DEST"

    sleep 2
    green "Installed and started."
    echo
    cmd_status
    echo
    echo "It starts automatically at login and restarts if it crashes."
    echo "Control it from Telegram: @Dhruv_jobagent_bot"
    echo
    warn "Two things to know:"
    echo "  - Closing a MacBook lid still sleeps it. Keep the lid open, or"
    echo "    connect an external display, or run: sudo pmset -b disablesleep 1"
    echo "  - Only one process may poll the bot token. Do not also run"
    echo "    scripts/start.py by hand while the service is up."
}

cmd_uninstall() {
    if [[ -f "$PLIST_DEST" ]]; then
        launchctl unload "$PLIST_DEST" 2>/dev/null || true
        rm -f "$PLIST_DEST"
        green "Uninstalled. Your data, logs and sessions are untouched."
    else
        echo "Not installed."
    fi
}

cmd_status() {
    if launchctl list | grep -q "$LABEL"; then
        local line pid
        line=$(launchctl list | grep "$LABEL")
        pid=$(echo "$line" | awk '{print $1}')
        if [[ "$pid" == "-" ]]; then
            red "Service loaded but NOT running (last exit: $(echo "$line" | awk '{print $2}'))"
            echo "Check: ./scripts/service.sh logs"
        else
            green "Running (pid $pid)"
            ps -p "$pid" -o pid,etime,%cpu,%mem,command | tail -n +1
        fi
    else
        echo "Not installed. Run: ./scripts/service.sh install"
    fi
    if [[ -f "$PROJECT_DIR/logs/service.err.log" ]]; then
        local errs
        # Match the log's severity column, not any line containing "error" -
        # notification type names like AGENT_ERROR live in healthy INFO lines.
        errs=$(tail -20 "$PROJECT_DIR/logs/service.err.log" 2>/dev/null \
               | grep -cE "(ERROR|CRITICAL)[[:space:]]+[a-z_.]+|^Traceback" || true)
        [[ "$errs" -gt 0 ]] && warn "$errs recent error line(s) - see: ./scripts/service.sh logs"
    fi
}

cmd_logs()    { tail -f "$PROJECT_DIR/logs/agent.log" "$PROJECT_DIR/logs/service.err.log" 2>/dev/null; }
cmd_stop()    { launchctl unload "$PLIST_DEST" 2>/dev/null && green "Stopped." || echo "Not running."; }
cmd_start()   { launchctl load -w "$PLIST_DEST" && green "Started."; }
cmd_restart() { cmd_stop; sleep 1; cmd_start; }

case "${1:-status}" in
    install)   cmd_install ;;
    uninstall) cmd_uninstall ;;
    status)    cmd_status ;;
    logs)      cmd_logs ;;
    start)     cmd_start ;;
    stop)      cmd_stop ;;
    restart)   cmd_restart ;;
    *) echo "usage: $0 {install|uninstall|status|start|stop|restart|logs}"; exit 1 ;;
esac
