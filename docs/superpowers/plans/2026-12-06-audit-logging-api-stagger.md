# Audit Logging, Judge Reasons, Jobs API, and Staggered Polls — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the bot's judge decisions observable and auditable (persist reasons + a read-only secured REST API), add per-step debug logging, and stagger each search's first poll by a random 0–600 s offset to reduce LinkedIn 429s.

**Architecture:** Extend the existing SQLite `jobs` table with a TSID id, title, link, and decision-reason columns; thread the judge's reason and the posting's title/link through the scheduler into the store; add a stdlib `ThreadingHTTPServer` (only when `API_PASSWORD` is set) that serves a paginated `GET /jobs`; stagger `next_poll_at` at search creation and re-stagger past-due searches on startup.

**Tech Stack:** Python 3.11, stdlib `sqlite3`, stdlib `http.server` + `secrets` + `time`, `pytest`, `ruff`, `mypy` (strict). No new runtime dependencies.

**Spec:** `docs/superpowers/specs/2026-12-06-audit-logging-api-stagger-design.md`

## Global Constraints

- Python ≥ 3.11; strict `mypy` (`mypy.ini`), `ruff` clean. No new runtime deps.
- `python-jobspy==1.5.0` (locked) — untouched by this work.
- The `Store` protocol (`store.py`) is the persistence boundary; the concrete impl is `sqlite_store.py`. Tests use an in-memory `SqliteStore(":memory:")` and stub `Scraper`/`Judge`/`Notifier` protocols.
- `SuitabilityState` is `Literal["UNKNOWN", "SUITABLE", "NOT_SUITABLE"]`.
- The DB may be recreated during development; the schema change does not need an in-place migration for old `jobs` rows (missing title/link/reason read as `N/A`).
- Config is env-only (`config.py` `load_config`).

## Review Focus

1. **A blank `API_PASSWORD` must not start a listener** — an unset password is the "auditing off" state, not an open endpoint. Test: `build_api(...)` returns `None` (or the server is not constructed) when password is empty.
2. **Constant-time auth comparison** — the `X-API-Key` check must not leak the password length via `==`. Test: wrong password returns 401; correct returns 200 (the comparison uses `secrets.compare_digest`).
3. **`id` ordering must be newest-first by time, not by insertion order** — two postings judged out of chronological order still list with the later-minted id first. Test: mint two ids, assert the one minted later sorts larger (numeric) and that `list_jobs` returns DESC order.
4. **Old rows (empty `title`/`job_url`/`decision_reason`) serialize as `null`, not `""`** — the client renders `N/A`, so empty string must not be mistaken for data. Test: a seeded-only posting with no title serializes `"title": null`.
5. **`API_PORT` is only read when `API_PASSWORD` is set** — a port with no password must not cause an error or a listener. Test: `load_config` with `API_PORT` set but `API_PASSWORD` empty yields `api_port` default/ignored without raising.

---

### Task 1: TSID module

**Files:**
- Create: `src/linkedin_job_checker/tsid.py`
- Test: `tests/test_tsid.py`

**Interfaces:**
- Produces: `new_tsid() -> int` — a non-negative int that fits SQLite signed 64-bit; `to_string(tsid: int) -> str` — Crockford base-32 of that int. (Later tasks import both.)

- [ ] **Step 1: Write the failing test**

```python
# tests/test_tsid.py
from linkedin_job_checker.tsid import new_tsid, to_string

def test_tsid_is_monotonically_increasing():
    previous = 0
    for _ in range(1000):
        value = new_tsid()
        assert value > previous
        previous = value

def test_tsid_fits_signed_64_bit():
    assert new_tsid() < 2**63

def test_to_string_roundtrip_is_stable_and_nonempty():
    tsid = new_tsid()
    s = to_string(tsid)
    assert isinstance(s, str) and s
    assert to_string(tsid) == s  # deterministic for the same int

def test_to_string_is_crockford_base32():
    # Crockford excludes I, L, O, U; sample a large value and check charset.
    s = to_string(2**62)
    assert all(c in "0123456789ABCDEFGHJKMNPQRSTVWXYZ" for c in s)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_tsid.py -v`
Expected: FAIL — `ModuleNotFoundError: linkedin_job_checker.tsid`

- [ ] **Step 3: Implement `new_tsid()` and `to_string()` in `src/linkedin_job_checker/tsid.py`**

42-bit millisecond timestamp high bits (`int(time.time() * 1000)`) + 22-bit random counter (`secrets.randbits(22)`) low bits, combined; a module-level "last issued" guard bumps the timestamp past the last value when two are minted in the same millisecond. `to_string` encodes the int with Crockford's base-32 alphabet (`0123456789ABCDEFGHJKMNPQRSTVWXYZ`), no padding.

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_tsid.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/tsid.py tests/test_tsid.py
git commit -m "feat: add TSID id generator"
```

---

### Task 2: Extend the jobs schema and store surface

**Files:**
- Modify: `src/linkedin_job_checker/store.py` (add `JobRecord`; change `mark_seen`/`set_suitability` signatures; add `list_jobs`; add `restagger_due`)
- Modify: `src/linkedin_job_checker/sqlite_store.py` (schema + implementations + `init` stagger params)
- Test: `tests/test_sqlite_store.py`

**Interfaces:**
- Consumes: `from linkedin_job_checker.tsid import new_tsid`
- Produces:
  - `@dataclass JobRecord: id:int, title:str, job_url:str, decision:SuitabilityState, decision_reason:str|None`
  - `mark_seen(search_id, board, board_job_id, *, title="", job_url="") -> None`
  - `set_suitability(search_id, board_job_id, state, reason=None) -> None`
  - `list_jobs(limit:int, offset:int) -> list[JobRecord]` (ordered `id DESC`)
  - `restagger_due(now:float) -> None`
  - `SqliteStore(db_path, *, stagger_seconds:int=600, now_fn=time.time)`

- [ ] **Step 1: Write the failing test**

```python
# tests/test_sqlite_store.py
def test_jobs_table_stores_title_link_and_decision_reason(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.mark_seen(sid, "linkedin", "j-1", title="Backend", job_url="https://ex/1")
    store.set_suitability(sid, "j-1", "SUITABLE", reason="strong match")
    row = store.list_jobs(10, 0)[0]
    assert row.title == "Backend"
    assert row.job_url == "https://ex/1"
    assert row.decision == "SUITABLE"
    assert row.decision_reason == "strong match"
    assert isinstance(row.id, int) and not isinstance(row.id, bool)

def test_list_jobs_orders_newest_first(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.mark_seen(sid, "linkedin", "j-1")
    store.mark_seen(sid, "linkedin", "j-2")
    rows = store.list_jobs(10, 0)
    assert [r.board_job_id for r in rows] == ["j-2", "j-1"]  # (see note below)

def test_list_jobs_paginates(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    for i in range(5):
        store.mark_seen(sid, "linkedin", f"j-{i}")
    assert len(store.list_jobs(2, 0)) == 2
    assert len(store.list_jobs(2, 4)) == 1

def test_unjudged_posting_is_unknown_with_none_reason(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.mark_seen(sid, "linkedin", "j-1")
    row = store.list_jobs(10, 0)[0]
    assert row.decision == "UNKNOWN"
    assert row.decision_reason is None

def test_add_search_staggers_first_poll(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"), now_fn=lambda: 1_000.0)
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    # not due immediately; due within the stagger window
    assert store.get_next_poll_due(1_000.0) == []
    assert sid in store.get_next_poll_due(1_000.0 + 600.0)

def test_restagger_due_spreads_past_due_searches(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"), now_fn=lambda: 1_000.0)
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.touch_search(sid, 0.0)  # simulate an old row that is past-due
    store.restagger_due(1_000.0)
    assert store.get_next_poll_due(1_000.0) == []
    assert sid in store.get_next_poll_due(1_000.0 + 600.0)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_sqlite_store.py -v`
Expected: FAIL on the new tests (missing `list_jobs`, `JobRecord`, new kwargs; existing tests may fail where `mark_seen`/`set_suitability` call sites need the new defaults — update only the still-valid existing tests, never weaken assertions).

- [ ] **Step 3: Implement schema + store methods**

`schema`: add `id INTEGER NOT NULL`, `title TEXT NOT NULL DEFAULT ''`, `job_url TEXT NOT NULL DEFAULT ''`, `decision_reason TEXT` to `jobs` (keeping the `(search_id, board, board_job_id)` primary key). `mark_seen` upserts with `title`/`job_url` (fills when the row is new; preserves existing suitability/reason and does not clobber a later vote's title by re-seeding). `set_suitability` gains `reason` and writes `decision_reason`. `list_jobs` returns `JobRecord`s ordered by `id DESC` with `LIMIT ? OFFSET ?`; the row needs `board_job_id` surfaced on `JobRecord` too (the two ordering tests above assert on it) — or assert ordering on `id` instead. `add_search` sets `next_poll_at = now_fn() + random.uniform(0, stagger_seconds)`; `restagger_due` rewrites any enabled row whose `next_poll_at <= now` to `now + random.uniform(0, stagger_seconds)`. Mint `id` via `new_tsid()`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_sqlite_store.py -v` then `uv run pytest`
Expected: PASS (whole suite)

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/store.py src/linkedin_job_checker/sqlite_store.py tests/test_sqlite_store.py
git commit -m "feat: persist title/link/reason with TSID id and stagger first polls"
```

---

### Task 3: Scheduler passes reasons + logs per-step counts

**Files:**
- Modify: `src/linkedin_job_checker/scheduler.py` (`poll_one`)
- Test: `tests/test_scheduler.py`

**Interfaces:**
- Consumes: `mark_seen(..., title=, job_url=)`, `set_suitability(..., reason=)` from Task 2; `JobPosting.title`/`job_url`.
- Produces: log records at `INFO` for "jobspy returned N postings" and "accepted A, rejected R"; `DEBUG` per-posting verdict with reason.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_scheduler.py
def test_poll_one_persists_judge_reason(caplog):
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_polled(search_id)
    scraper = StubScraper([_posting()])
    llm = StubJudge((False, "wrong stack"))
    notifier = StubNotifier()
    with caplog.at_level("INFO"):
        asyncio.run(poll_one(store, scraper, llm, notifier, search_id, CRITERIA))
    row = store.list_jobs(10, 0)[0]
    assert row.decision_reason == "wrong stack"
    assert row.decision == "NOT_SUITABLE"

def test_poll_one_logs_scrape_and_verdict_counts(caplog):
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    store.mark_polled(search_id)
    scraper = StubScraper([_posting("j-1"), _posting("j-2")])
    llm = StubJudge((True, "matches"), (False, "no"))
    notifier = StubNotifier()
    with caplog.at_level("INFO"):
        asyncio.run(poll_one(store, scraper, llm, notifier, search_id, CRITERIA))
    assert "returned 2 postings" in caplog.text
    assert "accepted 1, rejected 1" in caplog.text

def test_seed_poll_stores_title_and_link():
    store = SqliteStore(":memory:")
    search_id = _seed_search(store)
    scraper = StubScraper([_posting()])
    asyncio.run(poll_one(store, scraper, StubJudge(), StubNotifier(), search_id, CRITERIA))
    row = store.list_jobs(10, 0)[0]
    assert row.title == "Backend Engineer"
    assert row.job_url == "https://jobs.example/1"
    assert row.decision == "UNKNOWN"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_scheduler.py::test_poll_one_persists_judge_reason -v`
Expected: FAIL (reason not persisted / `list_jobs` empty)

- [ ] **Step 3: Implement the scheduler changes in `poll_one`**

After the scrape, log `INFO` the posting count. In the seed branch pass `title=posting.title, job_url=posting.job_url` to `mark_seen`. In the judge branch, capture `_reason` (not discard it) and pass it to `set_suitability(..., reason=_reason)`; record `accepted`/`rejected` tallies and log a final `INFO` summary, with a `DEBUG` line per posting carrying the reason.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_scheduler.py -v` then `uv run pytest`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/scheduler.py tests/test_scheduler.py
git commit -m "feat: persist judge reasons and log scrape/verdict counts"
```

---

### Task 4: Config for API password, port, and stagger window

**Files:**
- Modify: `src/linkedin_job_checker/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces: `Config.api_password: str` (default `""`), `Config.api_port: int` (default `8080`), `Config.stagger_seconds: int` (default `600`).

- [ ] **Step 1: Write the failing test**

```python
# tests/test_config.py
def test_load_config_new_defaults(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    cfg = load_config()
    assert cfg.api_password == ""
    assert cfg.api_port == 8080
    assert cfg.stagger_seconds == 600

def test_load_config_reads_api_and_stagger(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("API_PASSWORD", "s3cret")
    monkeypatch.setenv("API_PORT", "9000")
    monkeypatch.setenv("STAGGER_SECONDS", "120")
    cfg = load_config()
    assert cfg.api_password == "s3cret"
    assert cfg.api_port == 9000
    assert cfg.stagger_seconds == 120

def test_api_password_is_trimmed(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("API_PASSWORD", "  s3cret  ")
    cfg = load_config()
    assert cfg.api_password == "s3cret"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_config.py::test_load_config_new_defaults -v`
Expected: FAIL — `Config` has no `api_password`/`api_port`/`stagger_seconds`

- [ ] **Step 3: Implement the new config fields and parsing**

Add the three fields with the defaults above; read `API_PASSWORD` (trimmed) via `_read_str`, `API_PORT`/`STAGGER_SECONDS` via `_read_int`. No cross-validation (an empty password is valid; it just disables the API).

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_config.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/config.py tests/test_config.py
git commit -m "feat: add api_password, api_port, stagger_seconds config"
```

---

### Task 5: HTTP API for listing jobs

**Files:**
- Create: `src/linkedin_job_checker/api.py`
- Test: `tests/test_api.py`

**Interfaces:**
- Consumes: `Store.list_jobs(limit, offset)`, `JobRecord`, `to_string` from Task 1.
- Produces: `build_api(store, password, port) -> HTTPServer | None` (returns `None` when `password` is empty); the handler `GET /jobs?limit=&offset=` returns 200 with `{"jobs":[{"id","title","link","decision","decision_reason"}], "total":N}` sorted newest-first, 401 without the correct `X-API-Key`, serializes the TSID id via `to_string` (string) and `None` values as `null`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_api.py
import json
from urllib.request import Request, urlopen
from linkedin_job_checker.api import build_api
from linkedin_job_checker.sqlite_store import SqliteStore

def _start(store, password="s3cret", port=0):
    server = build_api(store, password, port)
    thread = __import__("threading").Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server

def _get(server, path, password="s3cret"):
    req = Request(f"http://{server.server_address[0]}:{server.server_address[1]}{path}",
                  headers={"X-API-Key": password})
    with urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read())

def test_no_password_means_no_server():
    store = SqliteStore(":memory:")
    assert build_api(store, "", 8080) is None

def test_requires_correct_api_key():
    store = SqliteStore(":memory:")
    server = _start(store)
    try:
        req = Request(f"http://localhost:{server.server_address[1]}/jobs")
        import urllib.error
        try:
            urlopen(req, timeout=5)
            assert False, "expected 401"
        except urllib.error.HTTPError as e:
            assert e.code == 401
    finally:
        server.shutdown()

def test_lists_jobs_with_string_ids_and_reasons():
    store = SqliteStore(":memory:")
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.mark_seen(sid, "linkedin", "j-1", title="Backend", job_url="https://ex/1")
    store.set_suitability(sid, "j-1", "SUITABLE", reason="matches")
    server = _start(store)
    try:
        status, body = _get(server, "/jobs?limit=10&offset=0")
        assert status == 200
        assert body["total"] == 1
        job = body["jobs"][0]
        assert isinstance(job["id"], str)
        assert job["title"] == "Backend"
        assert job["link"] == "https://ex/1"
        assert job["decision"] == "SUITABLE"
        assert job["decision_reason"] == "matches"
    finally:
        server.shutdown()

def test_missing_data_serializes_null():
    store = SqliteStore(":memory:")
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.mark_seen(sid, "linkedin", "j-1")  # no title/link, unjudged
    server = _start(store)
    try:
        _, body = _get(server, "/jobs")
        job = body["jobs"][0]
        assert job["title"] is None
        assert job["link"] is None
        assert job["decision_reason"] is None
    finally:
        server.shutdown()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_api.py -v`
Expected: FAIL — `ModuleNotFoundError: linkedin_job_checker.api`

- [ ] **Step 3: Implement `build_api` and the handler in `src/linkedin_job_checker/api.py`**

A `BaseHTTPRequestHandler` subclass parameterized with `store` and `password`; `do_GET` on `/jobs` parses `limit`/`offset` (clamped `limit` to `[1,200]`, `offset >= 0`, defaults `50`/`0`), checks the `X-API-Key` header with `secrets.compare_digest`, and on success writes `application/json` with the fields above (id via `to_string`, `link` = `job_url`, `decision` = the `suitability` string, `decision_reason` raw, `title`/`link`/`reason` as `null` when empty). `build_api` returns `None` when `password` is empty, else a `ThreadingHTTPServer` bound to `("0.0.0.0", port)`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_api.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/api.py tests/test_api.py
git commit -m "feat: add secured REST API to list jobs"
```

---

### Task 6: Wire API starter and re-stagger into `main`

**Files:**
- Modify: `src/linkedin_job_checker/main.py`
- Test: `tests/test_main.py`

**Interfaces:**
- Consumes: `build_api(store, config.api_password, config.api_port)`, `store.restagger_due(now)`.
- Produces: `main`/`_amain` starts the API thread (when password set) and calls `restagger_due` before `run`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_main.py
def test_amain_restaggers_and_starts_api_when_configured(monkeypatch):
    # assemble a minimal Config with api_password set; assert restagger_due
    # is called and an API server is constructed (patch build_api to record).
    ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_main.py -v`
Expected: FAIL (no such wiring)

- [ ] **Step 3: Implement the wiring in `main.py`**

In `_amain`, after building the store: call `store.restagger_due(time.time())`. When `config.api_password` is set, `server = build_api(store, config.api_password, config.api_port)` and run `serve_forever` in a daemon thread; shut it down in the `finally`. Structure the side effects behind small injectable seams (e.g. pass `build_api=build_api` and `now_fn` into `_amain`) so the test can assert without binding a real socket.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_main.py -v` then `uv run pytest`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/main.py tests/test_main.py
git commit -m "feat: start jobs API and re-stagger due searches on boot"
```

---

### Task 7: Docs and final verification

**Files:**
- Modify: `README.md` (config table: `API_PASSWORD`, `API_PORT`, `STAGGER_SECONDS`; a short "Audit API" section; note on `N/A` for pre-change rows)
- Modify: `Dockerfile` (optional `ENV` entries for the three new vars)

- [ ] **Step 1: Update README and Dockerfile**

Add the three vars to the config table with defaults, a short `GET /jobs` description (auth header, pagination, `N/A` behavior), and the Docker `ENV` lines matching `config.py` defaults.

- [ ] **Step 2: Run full verification**

Run: `uv run pytest && uv run ruff check . && uv run mypy src`
Expected: PASS (all green)

- [ ] **Step 3: Commit**

```bash
git add README.md Dockerfile
git commit -m "docs: document audit API and new env vars"
```

---

## Self-review notes

- **Spec coverage:** auditing reasons (Tasks 2–3), API (Task 5), debug logging (Task 3), stagger (Tasks 2, 4, 6), TSID id number-in-DB/string-in-API (Tasks 1, 2, 5), optional `API_PASSWORD` (Tasks 4, 5, 6), `N/A` for old rows (Task 5), DB recreated fine (Global Constraints). No gap found.
- **Type consistency:** `new_tsid() -> int`, `to_string(int) -> str`, `JobRecord`, `list_jobs(limit, offset)`, `set_suitability(..., reason)`, `restagger_due(now)` used consistently across tasks. Task 2's `list_jobs` ordering test asserts on `board_job_id` — the body must either expose `board_job_id` on `JobRecord` or assert on `id`; flagged inline to the implementer.
- **Review Focus:** items 1–5 each map to Task 5 (blank password, constant-time, null serialization), Task 1/2 (ordering), and Task 4 (port-without-password).
- **Proportion:** plan ≈ spec length; code blocks are limited to tests, interfaces, and one algorithm note (TSID bit layout).
