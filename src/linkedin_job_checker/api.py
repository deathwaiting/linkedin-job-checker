"""Read-only audit API: list judged jobs over HTTP.

A small stdlib ``ThreadingHTTPServer`` exposing ``GET /jobs``, so the owner
can audit the LLM judge's decisions (title, link, verdict, reason) without
touching Telegram. It runs in its own thread beside the bot; :func:`build_api`
returns ``None`` when no password is configured, which disables the surface
entirely (auditing is optional).

The endpoint is secured with HTTP Basic auth: every unauthenticated request
is answered with ``401`` and a ``WWW-Authenticate: Basic`` challenge, which
makes desktop and mobile browsers show their native username/password popup
(the configured username appears in the dialog text; the field itself cannot
be pre-filled). Credentials are compared in constant time as bytes, so a
non-ASCII password cannot raise. The TSID ``id`` is serialized as its string
form (see :mod:`linkedin_job_checker.tsid`); empty title/link/reason cells
become ``null`` so a consumer renders them as ``N/A`` rather than mistaking
them for data.
"""

from __future__ import annotations

import base64
import binascii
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
    store: Store, username: str, password: str
) -> type[BaseHTTPRequestHandler]:
    """Build a handler class closing over ``store``, ``username``, ``password``."""

    # Expected credential bytes and the challenge realm. The username is
    # embedded in the realm so the browser popup shows which account to sign
    # in as (the field itself cannot be pre-filled by the server).
    _expected = f"{username}:{password}".encode()
    _challenge = f'Basic realm="LinkedIn jobs audit (username: {username})"'

    class _Handler(BaseHTTPRequestHandler):
        def _requires_auth(self) -> bool:
            header = self.headers.get("Authorization", "")
            scheme, _, token = header.partition(" ")
            if scheme.lower() != "basic" or not token:
                return True
            try:
                supplied = base64.b64decode(token)
            except (binascii.Error, ValueError):
                return True
            return not secrets.compare_digest(supplied, _expected)

        def _send_json(
            self,
            status: int,
            payload: Any,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for name, value in (extra_headers or {}).items():
                self.send_header(name, value)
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
                        millis / 1000, tz=datetime.UTC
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
            # Auth is checked before path routing: the challenge must fire on
            # ANY unauthenticated request so the browser popup appears.
            if self._requires_auth():
                self._send_json(
                    401,
                    {"error": "unauthorized"},
                    extra_headers={"WWW-Authenticate": _challenge},
                )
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


def build_api(
    store: Store, username: str, password: str, port: int
) -> ThreadingHTTPServer | None:
    """Build the jobs API server, or ``None`` when ``password`` is empty.

    An empty password means auditing is disabled: no listener is created.
    Otherwise a ``ThreadingHTTPServer`` bound to ``("0.0.0.0", port)`` is
    returned (not started — the caller runs ``serve_forever``). Requests
    authenticate with HTTP Basic (``username``/``password``); unauthenticated
    requests get the ``WWW-Authenticate`` challenge that triggers the native
    browser login popup on desktop and mobile.
    """
    if not password:
        return None
    return ThreadingHTTPServer(
        ("0.0.0.0", port), _make_handler(store, username, password)
    )
