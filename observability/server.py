"""A tiny HTTP server exposing ``/health``, ``/status`` and ``/logs``.

Runs in a daemon thread on the port from ``HEALTH_PORT`` (default 8787), so a
supervisor, Docker healthcheck, or you with curl can answer:

* Is the agent running?
* Is the browser worker up?
* Is Telegram connected? Is Claude reachable?
* Are jobs being processed? Is anything stuck?
* Are there errors?

Bound to localhost by default. It exposes application state, so do not expose
it publicly without putting auth in front of it.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Callable, Dict, Optional

from core.logging_setup import get_logger, tail_events

log = get_logger(__name__)


class _Handler(BaseHTTPRequestHandler):
    #: Injected by :func:`start_health_server`.
    snapshot_provider: Callable[[], Dict[str, Any]] = staticmethod(dict)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        path = self.path.split("?")[0].rstrip("/") or "/"
        try:
            if path in {"/", "/health"}:
                self._json(self._health())
            elif path == "/status":
                self._json(self.snapshot_provider())
            elif path == "/logs":
                self._json({"events": tail_events(100)})
            else:
                self._json({"error": "not found", "paths": ["/health", "/status", "/logs"]}, 404)
        except Exception as exc:  # noqa: BLE001 - never crash the server thread
            self._json({"error": str(exc)}, 500)

    def _health(self) -> Dict[str, Any]:
        """Roll the snapshot up into a single healthy/unhealthy verdict."""
        snapshot = self.snapshot_provider()
        components = {
            "database": bool(snapshot.get("database", {}).get("ok")),
            "telegram": bool(snapshot.get("telegram", {}).get("ok")),
            "claude": bool(snapshot.get("claude", {}).get("ok")),
        }
        stats = snapshot.get("stats", {}) or {}
        stuck = int(stats.get("needs_review", 0)) + int(stats.get("captcha_blocked", 0))
        return {
            "status": "healthy" if all(components.values()) else "degraded",
            "components": components,
            "browser_running": bool(snapshot.get("browser", {}).get("running")),
            "safety": snapshot.get("safety"),
            "applications_in_flight": stats.get("applications_applying", 0),
            "waiting_on_human": (
                int(stats.get("applications_waiting_user", 0))
                + int(stats.get("applications_awaiting_approval", 0))
            ),
            "stuck": stuck,
            "errors_24h": stats.get("errors_24h", 0),
        }

    def _json(self, payload: Dict[str, Any], code: int = 200) -> None:
        body = json.dumps(payload, indent=2, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        # Route access logs through our logger instead of stderr.
        log.debug("health-server %s", fmt % args)


def start_health_server(
    snapshot_provider: Callable[[], Dict[str, Any]],
    *,
    port: int = 8787,
    host: str = "127.0.0.1",
) -> Optional[HTTPServer]:
    """Start the server in a daemon thread. Returns ``None`` if the port is taken."""
    _Handler.snapshot_provider = staticmethod(snapshot_provider)  # type: ignore[assignment]
    try:
        server = HTTPServer((host, port), _Handler)
    except OSError as exc:
        log.warning("Could not start health server on %s:%s - %s", host, port, exc)
        return None

    thread = threading.Thread(target=server.serve_forever, daemon=True, name="health-server")
    thread.start()
    log.info("Health endpoints at http://%s:%s/health /status /logs", host, port)
    return server
