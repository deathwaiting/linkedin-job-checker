# Basic-auth audit API Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the audit API's `X-API-Key` header gate with HTTP Basic auth so desktop and mobile browsers show their native username/password popup; username configurable via `API_USERNAME` (default `admin`), password stays `API_PASSWORD`.

**Architecture:** Three sequential tasks. First the config knob, then the auth switch in `api.py` **together with its only caller** `main.py` (one commit, so every commit is shippable — the real wiring only works with the new arity), then operator docs. The `/jobs` payload, pagination, and the empty-password-disables-the-API contract are untouched.

**Tech Stack:** Python 3.11+, stdlib `http.server` / `base64` / `secrets` (no new dependencies), pytest via `uv run pytest`, ruff, mypy (`uv run mypy src`).

**Spec:** `docs/superpowers/specs/2026-12-08-basic-auth-audit-api-design.md`

## Global Constraints

- Env var name: `API_USERNAME`; dataclass field `api_username: str`; constant `DEFAULT_API_USERNAME = "admin"`; read via `_read_str` (empty/whitespace falls back to the default).
- Empty `API_PASSWORD` still means the API is disabled: `build_api` returns `None`, no listener. Enable/disable logic is otherwise unchanged.
- Credential comparison stays constant-time via `secrets.compare_digest`, on **bytes** (a non-ASCII password must not raise `TypeError` → 500).
- Malformed `Authorization` headers (bad base64 padding, missing colon, non-Basic scheme, empty value) must yield the same `401` challenge, never a 500.
- `X-API-Key` is removed entirely — no fallback path.
- No TLS, no rate limiting, no cookie/session auth (owner accepted: the data is public).
- The working tree holds unrelated in-flight hunks in `src/linkedin_job_checker/scheduler.py` and `src/linkedin_job_checker/store.py` (a `DUPLICATE` verdict WIP). Never touch, stage, or commit them. Stage files **by name only** in every commit — never `git add -A`.
- Baseline suite state: `uv run pytest -q` → **2 failed, 212 passed**. Both failures (`test_scheduler.py::test_old_postings_are_filtered_out`, `test_scheduler.py::test_run_forwards_configured_age_window`) are caused by the in-flight WIP and are NOT this plan's concern. After each task the full suite must show exactly those same 2 failures and nothing new; targeted verification below uses specific test files, which must be fully green.
- Run everything with `uv run pytest` / `uv run ruff check` / `uv run mypy src`.

## Review Focus

- Unauthenticated hit on ANY path (e.g. `http://host:8080/`) → `401` carrying `WWW-Authenticate: Basic ...` — that header is the only thing that renders the native browser popup; pinned in Task 2 by `test_missing_credentials_returns_401_with_basic_challenge` (hits `/`, not `/jobs`).
- Password containing a colon (common!) → must still authenticate, split on the FIRST colon only; pinned in Task 2 by `test_password_containing_colon_authenticates`.
- Non-ASCII password typed into a mobile popup → must round-trip and must not crash the handler into a 500; pinned in Task 2 by `test_non_ascii_password_round_trips`.
- Malformed `Authorization` headers (bad padding, no colon, `Bearer` scheme, empty value) → same `401` challenge, never 500; pinned in Task 2 by `test_malformed_authorization_returns_401`.
- `start_audit_api` must pass `(username, password, port)` in that order to `build_api_fn` — a swap silently changes the expected credential; pinned in Task 2 by the `test_main.py` fakes asserting the exact values/tuple.

---

### Task 1: Config knob `API_USERNAME`

**Files:**
- Modify: `src/linkedin_job_checker/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `DEFAULT_API_USERNAME = "admin"` module constant; `Config.api_username: str` field (default `"admin"`); env `API_USERNAME` via `_read_str`. Consumed by Task 2's wiring.

- [ ] **Step 1: Write the failing tests** in `tests/test_config.py` (same style as the existing `api_password` tests):

```python
def test_api_username_defaults_to_admin(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    assert load_config().api_username == "admin"


def test_api_username_env_override(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("API_USERNAME", "boss")
    assert load_config().api_username == "boss"


def test_api_username_blank_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("API_USERNAME", "   ")
    assert load_config().api_username == "admin"
```

- [ ] **Step 2: Run** `uv run pytest tests/test_config.py -q` → FAIL (no `api_username` attribute).

- [ ] **Step 3: Implement** in `config.py`: add `DEFAULT_API_USERNAME = "admin"` next to `DEFAULT_API_PORT` (line ~24); add field `api_username: str = DEFAULT_API_USERNAME` immediately after the `api_password` field (~line 47); in `load_config` add `api_username=_read_str("API_USERNAME", DEFAULT_API_USERNAME)` immediately after the `api_password=` line (~line 114). Nothing else changes — no validation, no enable/disable coupling.

- [ ] **Step 4: Run** `uv run pytest tests/test_config.py -q` → PASS.

- [ ] **Step 5: Commit** (stage by name; the WIP files must stay unstaged):

```bash
git add src/linkedin_job_checker/config.py tests/test_config.py
git commit -m "feat: configurable API_USERNAME (default admin) for audit API auth"
```

### Task 2: Basic auth in the API server, wired through `main.py`

**Files:**
- Modify: `src/linkedin_job_checker/api.py` (whole auth surface + module docstring)
- Modify: `src/linkedin_job_checker/main.py` (`start_audit_api`, ~lines 89-107)
- Test: `tests/test_api.py`
- Test: `tests/test_main.py`

**Interfaces:**
- Consumes: `Config.api_username` from Task 1.
- Produces: `build_api(store: Store, username: str, password: str, port: int) -> ThreadingHTTPServer | None` (same `None`-when-no-password contract); `_make_handler(store: Store, username: str, password: str) -> type[BaseHTTPRequestHandler]`; `start_audit_api(..., build_api_fn: Callable[[Store, str, str, int], ThreadingHTTPServer | None] = build_api)`. Task 3 documents these.

- [ ] **Step 1: Rewrite the test helpers and the failing tests** in `tests/test_api.py`. Replace the module-level helpers with:

```python
import base64
import json
import urllib.error
from urllib.request import Request, urlopen

from linkedin_job_checker.api import build_api
from linkedin_job_checker.parameters import SearchParameters
from linkedin_job_checker.sqlite_store import SqliteStore


def _basic(username: str, password: str) -> str:
    raw = base64.b64encode(f"{username}:{password}".encode("utf-8"))
    return "Basic " + raw.decode("ascii")


def _start(store, username="admin", password="s3cret", port=0):
    server = build_api(store, username, password, port)
    thread = __import__("threading").Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _get(server, path, username="admin", password="s3cret"):
    req = Request(
        f"http://{server.server_address[0]}:{server.server_address[1]}{path}",
        headers={"Authorization": _basic(username, password)},
    )
    with urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read())


def _status(server, path, username="admin", password="s3cret"):
    req = Request(
        f"http://{server.server_address[0]}:{server.server_address[1]}{path}",
        headers={"Authorization": _basic(username, password)},
    )
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
```

Update `test_no_password_means_no_server` to the new signature: `assert build_api(store, "admin", "", 8080) is None`. The four existing payload tests keep their bodies (they inherit the new `_get` helper). Replace `test_requires_correct_api_key` with:

```python
def test_missing_credentials_returns_401_with_basic_challenge():
    store = SqliteStore(":memory:")
    server = _start(store)
    try:
        # Hit a non-/jobs path on purpose: the auth challenge must fire on
        # ANY path, and the WWW-Authenticate header is what makes browsers
        # (desktop and mobile) show their native login popup.
        req = Request(f"http://localhost:{server.server_address[1]}/")
        try:
            urlopen(req, timeout=5)
        except urllib.error.HTTPError as e:
            assert e.code == 401
            challenge = e.headers["WWW-Authenticate"]
            assert challenge.startswith("Basic ")
            assert "admin" in challenge
        else:
            raise AssertionError("expected 401")
    finally:
        server.shutdown()


def test_wrong_username_or_password_returns_401():
    store = SqliteStore(":memory:")
    server = _start(store)
    try:
        assert _status(server, "/jobs", "wrong", "s3cret") == 401
        assert _status(server, "/jobs", "admin", "wrong") == 401
        assert _status(server, "/jobs", "admin", "s3cret") == 200
    finally:
        server.shutdown()


def test_custom_username_rejects_default():
    store = SqliteStore(":memory:")
    server = _start(store, username="boss")
    try:
        assert _status(server, "/jobs", "boss", "s3cret") == 200
        assert _status(server, "/jobs", "admin", "s3cret") == 401
    finally:
        server.shutdown()


def test_password_containing_colon_authenticates():
    store = SqliteStore(":memory:")
    server = _start(store, password="s3:cret")
    try:
        assert _status(server, "/jobs", "admin", "s3:cret") == 200
    finally:
        server.shutdown()


def test_non_ascii_password_round_trips():
    store = SqliteStore(":memory:")
    server = _start(store, password="pässwörd")
    try:
        assert _status(server, "/jobs", "admin", "pässwörd") == 200
        assert _status(server, "/jobs", "admin", "pässwördx") == 401
    finally:
        server.shutdown()


def test_malformed_authorization_returns_401():
    store = SqliteStore(":memory:")
    server = _start(store)
    try:
        base = f"http://localhost:{server.server_address[1]}/jobs"
        for header in [
            "Basic !!!not-base64!!!",          # non-alphabet garbage
            "Basic YQ",                         # valid alphabet, bad padding
            "Basic " + base64.b64encode(b"nocolonhere").decode(),
            "Bearer whatever",                  # wrong scheme
            "",                                 # empty value
        ]:
            req = Request(base, headers={"Authorization": header})
            try:
                urlopen(req, timeout=5)
            except urllib.error.HTTPError as e:
                assert e.code == 401, header
                assert e.headers["WWW-Authenticate"].startswith("Basic ")
            else:
                raise AssertionError(f"expected 401 for {header!r}")
    finally:
        server.shutdown()
```

- [ ] **Step 2: Run** `uv run pytest tests/test_api.py -q` → FAIL (signature mismatch / no challenge header).

- [ ] **Step 3: Implement** in `src/linkedin_job_checker/api.py`:
  - `_make_handler(store: Store, username: str, password: str)`; inside the closure compute once: `_expected = f"{username}:{password}".encode("utf-8")` and `_challenge = f'Basic realm="LinkedIn jobs audit (username: {username})"'`. (No realm escaping — the username is owner-set via env.)
  - `_requires_auth(self) -> bool`: read `Authorization`; `scheme, _, token = header.partition(" ")`; reject when `scheme.lower() != "basic"` or `token` is empty; `base64.b64decode(token)` inside `try/except (binascii.Error, ValueError)` → reject on failure; otherwise return `not secrets.compare_digest(supplied, _expected)` — bytes on both sides, so the first-colon rule, colon-in-password, and non-ASCII cases all fall out of one constant-time comparison. Import `base64` and `binascii`.
  - `_send_json(self, status, payload, extra_headers=None)`: send each `extra_headers` entry via `send_header` before `end_headers`.
  - In `do_GET`, the auth branch becomes `self._send_json(401, {"error": "unauthorized"}, extra_headers={"WWW-Authenticate": _challenge})`. Auth stays checked BEFORE path routing.
  - `build_api(store: Store, username: str, password: str, port: int)`: same empty-password → `None` contract; pass username through to `_make_handler`.
  - Update the module docstring: endpoint secured by HTTP Basic auth (`API_USERNAME`/`API_PASSWORD`), the `WWW-Authenticate` challenge triggers the native browser popup on desktop and mobile, constant-time byte comparison. Remove the `X-API-Key` wording.

- [ ] **Step 4: Wire `main.py`**: `build_api_fn: Callable[[Store, str, str, int], ThreadingHTTPServer | None] = build_api`; the call becomes `build_api_fn(store, config.api_username, config.api_password, config.api_port)` (username FIRST). Adjust the docstring line about the empty password only if its wording referenced the header.

- [ ] **Step 5: Update `tests/test_main.py`**: `_config` gains an `api_username="admin"` parameter passed into `Config(...)`; both `fake_build` stubs take `(store, username, password, port)`. In `test_start_audit_api_disabled_when_build_returns_none`: `calls.append((username, password, port))` and assert `calls == [("admin", "", 8080)]`. In `test_start_audit_api_runs_server_when_password_set`: build the config with `api_username="boss"` and have the fake assert `username == "boss"`, `password == "s3cret"`, `port == 9090` — this pins the argument order.

- [ ] **Step 6: Verify** `uv run pytest tests/test_api.py tests/test_main.py tests/test_config.py -q` → PASS; `uv run ruff check` → clean; `uv run mypy src` → clean; `uv run pytest -q` → exactly the 2 known WIP failures, nothing new.

- [ ] **Step 7: Commit** (stage by name):

```bash
git add src/linkedin_job_checker/api.py src/linkedin_job_checker/main.py tests/test_api.py tests/test_main.py
git commit -m "feat: replace X-API-Key with HTTP Basic auth on the audit API"
```

### Task 3: Operator docs (README + Dockerfiles)

**Files:**
- Modify: `README.md` (config table ~line 57; Audit API section ~lines 78-99)
- Modify: `Dockerfile` (~line 44)
- Modify: `Dockerfile.debug` (~line 41)

**Interfaces:**
- Consumes: the behavior shipped by Tasks 1-2 (`API_USERNAME` default `admin`, Basic auth, native popup).
- Produces: nothing (docs only).

- [ ] **Step 1: README config table** — add a row directly after the `API_PASSWORD` row:

```
| `API_USERNAME` | no | `admin` | Username for the audit API's HTTP Basic auth. |
```

- [ ] **Step 2: README Audit API section** — replace the `X-API-Key` example block with:

```
GET /jobs?limit=50&offset=0

curl -u admin:$API_PASSWORD http://localhost:8080/jobs
```

and replace the **Auth** bullet with:

```
- **Auth** — HTTP Basic: username `API_USERNAME` (default `admin`), password
  `API_PASSWORD`, compared in constant time. Missing or wrong credentials
  return `401` with a `WWW-Authenticate: Basic` challenge, so any browser —
  desktop or mobile — shows its native login popup (the username appears in
  the dialog text) and keeps the credentials for the session. Opening any
  URL on the port triggers the challenge.
```

- [ ] **Step 3: Dockerfiles** — in both `Dockerfile` and `Dockerfile.debug`, add `API_USERNAME="admin" \` on its own line immediately before `API_PASSWORD="" \`.

- [ ] **Step 4: Verify** — `uv run pytest -q` → still exactly the 2 known WIP failures; `grep -n "API_USERNAME" README.md Dockerfile Dockerfile.debug` shows the new entries; read the rendered Audit API section once for coherence.

- [ ] **Step 5: Commit** (stage by name):

```bash
git add README.md Dockerfile Dockerfile.debug
git commit -m "docs: document Basic-auth audit API (README, Dockerfiles)"
```