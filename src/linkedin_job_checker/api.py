"""Read-only audit API: list judged jobs over HTTP.

A small stdlib ``ThreadingHTTPServer`` exposing ``GET /jobs``, so the owner
can audit the LLM judge's decisions (title, link, verdict, reason) without
touching Telegram. It runs in its own thread beside the bot; :func:`build_api`
returns ``None`` when no password is configured, which disables the surface
entirely (auditing is optional).

The endpoint is secured by a fixed password sent as the ``X-API-Key`` header,
compared in constant time so the check leaks nothing about the password
length. The TSID ``id`` is serialized as its string form (see
:mod:`linkedin_job_checker.tsid`); empty title/link/reason cells become
``null`` so a consumer renders them as ``N/A`` rather than mistaking them for
data.
"""

from __future__ import annotations

import datetime
import json
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from linkedin_job_checker.store import Store
from linkedin_job_checker.tsid import from_tsid, to_string

#: Clamp bounds for the ``limit`` query parameter.
_MIN_LIMIT = 1
_MAX_LIMIT = 200
#: Defaults when ``limit``/``offset`` are absent.
_DEFAULT_LIMIT = 50
_DEFAULT_OFFSET = 0


def _make_handler(
    store: Store, password: str
) -> type[BaseHTTPRequestHandler]:
    """Build a handler class closing over ``store`` and ``password``."""

    class _Handler(BaseHTTPRequestHandler):
        def _requires_auth(self) -> bool:
            supplied = self.headers.get("X-API-Key", "")
            return not secrets.compare_digest(supplied, password)

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _parse_pagination(self) -> tuple[int, int]:
            query = parse_qs(urlparse(self.path).query)
            try:
                limit = int(query.get("limit", [_DEFAULT_LIMIT])[0])
            except (TypeError, ValueError):
                limit = _DEFAULT_LIMIT
            try:
                offset = int(query.get("offset", [_DEFAULT_OFFSET])[0])
            except (TypeError, ValueError):
                offset = _DEFAULT_OFFSET
            limit = max(_MIN_LIMIT, min(_MAX_LIMIT, limit))
            offset = max(0, offset)
            return limit, offset

        def _job_payload(self, record: Any) -> dict[str, Any]:
            fetched_at = None
            if record.id:
                millis = from_tsid(record.id)
                fetched_at = (
                    datetime.datetime.fromtimestamp(
                        millis / 1000, tz=datetime.timezone.utc
                    )
                    .isoformat()
                    .replace("+00:00", "Z")
                )
            return {
                "id": to_string(record.id),
                "title": record.title or None,
                "link": record.job_url or None,
                "decision": record.decision,
                "decision_reason": record.decision_reason,
                "fetched_at": fetched_at,
                "location": record.location or None,
                "date_posted": record.date_posted or None,
                "is_remote": record.is_remote,
            }

        def do_GET(self) -> None:  # noqa: N802 (stdlib handler entry point)
            if self._requires_auth():
                self._send_json(401, {"error": "unauthorized"})
                return
            path = urlparse(self.path).path
            if path != "/jobs":
                self._send_json(404, {"error": "not found"})
                return
            limit, offset = self._parse_pagination()
            jobs = [self._job_payload(r) for r in store.list_jobs(limit, offset)]
            self._send_json(200, {"jobs": jobs, "total": store.count_jobs()})

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Silence the default per-request stderr logging; the app logs
            # its own pipeline steps and needs no access-log noise.
            return

    return _Handler


def build_api(store: Store, password: str, port: int) -> ThreadingHTTPServer | None:
    """Build the jobs API server, or ``None`` when ``password`` is empty.

    An empty password means auditing is disabled: no listener is created.
    Otherwise a ``ThreadingHTTPServer`` bound to ``("0.0.0.0", port)`` is
    returned (not started — the caller runs ``serve_forever``).
    """
    if not password:
        return None
    return ThreadingHTTPServer(("0.0.0.0", port), _make_handler(store, password))
