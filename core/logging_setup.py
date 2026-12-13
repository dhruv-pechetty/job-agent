"""Structured logging with secret redaction.

Two sinks:

* a human-readable console/rotating-file log (``logs/agent.log``)
* a machine-readable JSON-lines event log (``logs/events.jsonl``) used by the
  dashboard and the ``/logs`` observability endpoint.

Every record passes through :class:`RedactionFilter`, which masks anything that
looks like an API key, bot token, cookie or auth header so secrets never reach
disk. See ``PRIVACY`` in the README.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import re
import time
from typing import Any, Dict, Optional

from core.config import LOG_DIR, get_settings

EVENT_LOG = LOG_DIR / "events.jsonl"

# Patterns that must never be written to disk in the clear.
_SECRET_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{10,}"),
    re.compile(r"\b\d{8,12}:[A-Za-z0-9_\-]{30,}\b"),  # Telegram bot token
    re.compile(r"(?i)(authorization|x-api-key|cookie|set-cookie)\s*[:=]\s*\S+"),
    re.compile(r"(?i)(api[_-]?key|token|password|secret)\s*[:=]\s*['\"]?[^\s'\",}]{6,}"),
]

_MASK = "[REDACTED]"


def redact(text: str) -> str:
    """Mask any secret-looking substring."""
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(_MASK, text)
    return text


class RedactionFilter(logging.Filter):
    """Applies :func:`redact` to the formatted message of every record."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - defensive
            return True
        cleaned = redact(message)
        if cleaned != message:
            record.msg = cleaned
            record.args = ()
        return True


_configured = False


def setup_logging(level: Optional[str] = None) -> None:
    """Configure root logging. Idempotent."""
    global _configured
    if _configured:
        return

    settings = get_settings()
    log_level = (level or settings.log_level).upper()
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    settings.log_file.parent.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(log_level)
    root.handlers.clear()

    fmt = logging.Formatter(
        fmt="%(asctime)s  %(levelname)-8s  %(name)-28s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console = logging.StreamHandler()
    console.setFormatter(fmt)
    console.addFilter(RedactionFilter())
    root.addHandler(console)

    file_handler = logging.handlers.RotatingFileHandler(
        settings.log_file, maxBytes=5_000_000, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    file_handler.addFilter(RedactionFilter())
    root.addHandler(file_handler)

    # Playwright and httpx are extremely chatty at DEBUG.
    for noisy in ("httpx", "httpcore", "asyncio", "anthropic"):
        logging.getLogger(noisy).setLevel(max(logging.WARNING, getattr(logging, log_level, 20)))

    _configured = True


def get_logger(name: str) -> logging.Logger:
    """Return a namespaced logger, configuring logging on first use."""
    setup_logging()
    return logging.getLogger(name)


def log_event(
    event_type: str,
    message: str = "",
    *,
    application_id: Optional[int] = None,
    job_id: Optional[int] = None,
    **metadata: Any,
) -> Dict[str, Any]:
    """Append one structured event to ``logs/events.jsonl`` and the text log.

    Returns the event dict so callers can also persist it to ``agent_events``.
    """
    setup_logging()
    record: Dict[str, Any] = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
        "type": event_type,
        "application_id": application_id,
        "job_id": job_id,
        "message": redact(message),
        "metadata": json.loads(redact(json.dumps(metadata, default=str))),
    }

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with EVENT_LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, default=str) + "\n")

    detail = " ".join(f"{k}={v}" for k, v in metadata.items() if v is not None)
    logging.getLogger("event").info(
        "%s %s%s", event_type, record["message"], f" [{detail}]" if detail else ""
    )
    return record


def tail_events(limit: int = 50) -> list[Dict[str, Any]]:
    """Return the last ``limit`` structured events, newest last."""
    if not EVENT_LOG.exists():
        return []
    lines = EVENT_LOG.read_text(encoding="utf-8").splitlines()[-limit:]
    out: list[Dict[str, Any]] = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out
