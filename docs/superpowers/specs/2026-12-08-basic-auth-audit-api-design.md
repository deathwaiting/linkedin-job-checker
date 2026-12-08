# Design: HTTP Basic auth for the audit API (native browser login popup)

Date: 2026-12-08

## Intent & why

The audit API (`GET /jobs`) is currently secured by a fixed password sent as
the `X-API-Key` header. A custom header can never trigger a browser's native
login UI — the owner wants to open the API directly in a browser (desktop and
mobile) and have the browser's own username/password popup appear. That
behavior is produced only by an HTTP `401` carrying a `WWW-Authenticate`
challenge; HTTP Basic auth is the standard mechanism that desktop browsers
(Chrome, Firefox, Safari, Edge) and mobile browsers (iOS Safari, Android
Chrome) all render natively.

## Goals

- Replace the `X-API-Key` gate with HTTP Basic auth (removed, not kept as a
  fallback).
- Username configurable via a new `API_USERNAME` env var, default `admin`;
  password stays `API_PASSWORD` (empty password still disables the API
  entirely — no listener).
- Every unauthenticated request answers `401` with
  `WWW-Authenticate: Basic realm="..."`, so the native popup shows on any
  path, desktop or mobile.
- The configured username appears in the realm text, which browsers display
  inside the popup (the closest possible to "returning the default to the
  browser"; pre-filling the username field is not possible in any browser).

## Non-goals

- No TLS, no rate limiting, no lockout: the served data is public per the
  owner; the password itself still crosses the network base64-encoded, which
  is accepted.
- No cookie/session auth, no HTML login page, no logout.
- No change to the `/jobs` payload, pagination, or enable/disable semantics.

## Constraints

- Stdlib-only HTTP server (`http.server`) — the project has no web framework.
- Keep the constant-time credential comparison (`secrets.compare_digest`)
  that the current design documents; compare **bytes** so a non-ASCII
  password typed into the popup cannot raise `TypeError` (→ 500).
- Malformed `Authorization` headers (bad base64, missing colon, non-Basic
  scheme) must yield the same `401` challenge, never a 500.
- `start_audit_api` in `main.py` injects `build_api_fn` for tests; its
  signature changes with `build_api`'s.

## Approaches considered

- **(chosen)** HTTP Basic auth on the existing `ThreadingHTTPServer`: parse
  `Authorization: Basic <base64>`, constant-time compare `username:password`
  bytes, challenge with `WWW-Authenticate: Basic realm=...` on failure. The
  only mechanism that produces the native popup on both desktop and mobile.
- Rejected: keeping `X-API-Key` alongside Basic — two auth paths to test and
  document for a single-user tool; `curl -u user:pass` covers scripted use.
- Rejected: Digest auth — also triggers a popup but is more stateful, poorly
  supported by simple clients, and buys nothing here (public data).
- Rejected: HTML login form + session cookie — custom UI, exactly what the
  owner does not want.

## The design

### 1. `config.py`

- `DEFAULT_API_USERNAME = "admin"`.
- `Config.api_username: str` field, read via `_read_str("API_USERNAME",
  DEFAULT_API_USERNAME)` (empty/whitespace falls back to the default, like
  every other string knob). Enablement logic untouched: empty `api_password`
  still means the API is off.

### 2. `api.py`

- `_make_handler(store, username, password)` — closes over both.
- Auth check: read `Authorization`; must start with `Basic ` (case-insensitive
  scheme per RFC 7617); base64-decode the remainder (tolerating whitespace
  padding errors via `validate=False`-style decoding, catching
  `binascii.Error`/`ValueError`); split on the **first** `:`; constant-time
  compare the whole `username:password` byte string against the expected one.
  Missing header, wrong scheme, bad base64, missing colon, wrong credentials
  → all the same `401` path.
- The `401` response gains `WWW-Authenticate: Basic realm="LinkedIn jobs
  audit (username: <username>)"`. The realm is built from the configured
  username at handler-construction time. The JSON error body
  (`{"error": "unauthorized"}`) is kept for API clients.
- `build_api(store, username, password, port)` — same `None`-when-no-password
  contract.
- Module docstring updated: Basic auth, native popup, constant-time bytes
  comparison.

### 3. `main.py`

- `start_audit_api` passes `config.api_username` to `build_api_fn`; the
  `build_api_fn` callable type becomes `(Store, str, str, int)`.

### 4. Tests

- `tests/test_api.py`: `_get` helper switches to an `Authorization: Basic`
  header; new cases — no creds → `401` **and** `WWW-Authenticate: Basic`
  header present; valid default creds → `200`; wrong username → `401`; wrong
  password → `401`; custom username accepted while default `admin` rejected;
  malformed `Authorization` (bad base64 / no colon) → `401`, not `500`;
  password containing a colon still authenticates (first-colon split);
  non-ASCII password does not 500.
- `tests/test_config.py`: `API_USERNAME` default (`admin`) and override.
- `tests/test_main.py`: `fake_build` signature updated to the new arity.

### 5. Docs & Dockerfiles

- README config table: `API_USERNAME` row (no, `admin`, Basic-auth username).
- README Audit API section: auth rewritten around Basic auth; example becomes
  `curl -u admin:$API_PASSWORD http://host:8080/jobs`; note that browsers
  show the native popup and keep credentials per session.
- `Dockerfile` / `Dockerfile.debug`: `API_USERNAME="admin"` added next to
  `API_PASSWORD=""` for discoverability.

## What's left to the builder

- Exact helper shape for the credential parse (a small module-level function
  returning `bool` is fine).
- Whether the challenge headers are added inside `_send_json` via an optional
  extra-headers argument or a dedicated `_send_unauthorized` method.

## Approved choices (from the conversation)

- Replace `X-API-Key` entirely (owner: "replace x-api-key").
- Username configurable, default `admin` (owner's request); realm carries the
  username as the only browser-visible hint.
- No TLS concerns — "this is actually public data" (owner).