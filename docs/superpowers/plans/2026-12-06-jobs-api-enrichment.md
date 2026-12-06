# Jobs API Enrichment Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add `fetched_at`, `location`, `date_posted`, and `is_remote` to the `GET /jobs` audit API response.

**Architecture:** `fetched_at` is derived from the existing TSID `id` via a new `from_tsid()` helper. `location`, `date_posted`, and `is_remote` are captured from JobSpy at scrape time, threaded through the `JobPosting` dataclass → `mark_seen` → the `jobs` table → `list_jobs` → the API payload. A schema migration adds the three new columns to existing databases.

**Tech Stack:** Python 3.11+, stdlib `sqlite3`/`http.server`, `python-jobspy==1.5.0`, pytest.

**Spec:** `docs/superpowers/specs/2026-12-06-jobs-api-enrichment-design.md`

## Global Constraints

- SQLite state, stdlib-only persistence (`sqlite3`, no ORM).
- `python-jobspy==1.5.0` (locked). DataFrame columns: `location` (string), `date_posted` (`datetime.date`), `is_remote` (`bool | None`).
- `JobPosting` is constructed positionally in `tests/test_notify.py` (`JobPosting("linkedin", "1", "t", "c", "http://j", "http://c", "x" * 5000)`); new fields MUST be appended after `description` to preserve positional order.
- New `JobPosting` fields must be defaulted so existing constructions in tests and callers keep working.
- `is_remote` serializes as `true`/`false`/`null`; `date_posted` as ISO `YYYY-MM-DD` or `null`; `fetched_at` as ISO-8601 UTC or `null` (when id is `0`).
- No backfill: pre-existing rows render the new fields as `null`.

## Review Focus

- **`is_remote` is `None` (unknown)** — must serialize as `null`, not `false` or a crash. Pinned in Task 4.
- **`date_posted` is `None`/NaN** — must serialize as `null`, not `"None"` or `"nan"`. Pinned in Task 2.
- **`location` is empty/NaN** — must serialize as `null`, not `""` or `"nan"`. Pinned in Task 2.
- **TSID `id` is `0`** — `fetched_at` must be `null`, not epoch `1970-01-01`. Pinned in Task 1.
- **Old database without the new columns** — must migrate in place without losing rows. Pinned in Task 3.

---

### Task 1: `from_tsid` helper

**Files:**
- Modify: `src/linkedin_job_checker/tsid.py`
- Test: `tests/test_tsid.py` (create)

**Interfaces:**
- Produces: `from_tsid(tsid: int) -> int` — returns the Unix-millisecond timestamp encoded in the high 42 bits (`tsid >> _TIMESTAMP_SHIFT`).

- [ ] **Step 1: Write the failing test**

Create `tests/test_tsid.py`:

```python
from linkedin_job_checker.tsid import from_tsid, new_tsid, to_string


def test_from_tsid_recovers_millis():
    tsid = new_tsid()
    millis = from_tsid(tsid)
    assert millis > 0
    # Round-trips: the timestamp is the high 42 bits.
    assert (millis << 22) <= tsid < ((millis + 1) << 22)


def test_from_tsid_zero_is_zero():
    assert from_tsid(0) == 0


def test_to_string_roundtrip_is_stable():
    # to_string already exists; guard against regressions while we're here.
    assert to_string(0) == "0"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_tsid.py -v`
Expected: FAIL with `ImportError: cannot import name 'from_tsid'`.

- [ ] **Step 3: Implement `from_tsid(tsid: int) -> int` in `src/linkedin_job_checker/tsid.py`**

Add below `to_string`:

```python
def from_tsid(tsid: int) -> int:
    """Return the Unix-millisecond timestamp encoded in ``tsid``'s high bits."""
    return tsid >> _TIMESTAMP_SHIFT
```

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_tsid.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/tsid.py tests/test_tsid.py
git commit -m "feat: add from_tsid to recover the timestamp from a TSID"
```

---

### Task 2: Capture location, date_posted, is_remote in the scraper

**Files:**
- Modify: `src/linkedin_job_checker/scraper.py` (`JobPosting` dataclass and `_to_posting`)
- Test: `tests/test_scraper.py`

**Interfaces:**
- Consumes: nothing new.
- Produces: `JobPosting` gains `location: str = ""`, `date_posted: str = ""`, `is_remote: bool | None = None` (appended after `description`).

- [ ] **Step 1: Write the failing test**

In `tests/test_scraper.py`, extend `_fake_df()` rows to include `location`, `date_posted`, `is_remote`, and add a test:

```python
import datetime

def test_scrape_maps_location_date_and_remote(monkeypatch):
    df = pd.DataFrame([
        {
            "site": "linkedin",
            "id": "li-1",
            "title": "Go Engineer",
            "company": "Acme",
            "job_url": "https://ex/1",
            "description": None,
            "location": "Cairo, Egypt",
            "date_posted": datetime.date(2026, 12, 1),
            "is_remote": True,
        },
        {
            "site": "linkedin",
            "id": "li-2",
            "title": "Backend",
            "company": "Beta",
            "job_url": "https://ex/2",
            "description": None,
            "location": None,
            "date_posted": None,
            "is_remote": None,
        },
    ])
    monkeypatch.setattr(scraper, "jobspy_scrape", lambda **kwargs: df)
    postings = asyncio.run(scrape(PARAMS))
    assert postings[0].location == "Cairo, Egypt"
    assert postings[0].date_posted == "2026-12-01"
    assert postings[0].is_remote is True
    assert postings[1].location == ""
    assert postings[1].date_posted == ""
    assert postings[1].is_remote is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_scraper.py::test_scrape_maps_location_date_and_remote -v`
Expected: FAIL (assertion on `postings[0].location`).

- [ ] **Step 3: Extend `JobPosting` and `_to_posting` in `src/linkedin_job_checker/scraper.py`**

Add the three fields to `JobPosting` (after `description`), and in `_to_posting` map:

- `location=_text(row.get("location"))`
- `date_posted`: read `row.get("date_posted")`; if it is a `datetime.date`, use `.isoformat()`; otherwise `""` (use `_text` for the non-date fallback).
- `is_remote`: `row.get("is_remote")` when it is a `bool`, else `None` (guard against NaN/None).

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_scraper.py -v`
Expected: PASS (all scraper tests, including the existing `test_scrape_calls_jobspy` which must still pass with the defaulted fields).

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/scraper.py tests/test_scraper.py
git commit -m "feat: capture location, date_posted, and is_remote from JobSpy"
```

---

### Task 3: Persist the new fields in the store

**Files:**
- Modify: `src/linkedin_job_checker/store.py` (`JobRecord` dataclass, `mark_seen` signature)
- Modify: `src/linkedin_job_checker/sqlite_store.py` (`_SCHEMA`, migration, `mark_seen`, `list_jobs`)
- Test: `tests/test_sqlite_store.py`

**Interfaces:**
- Consumes: `JobPosting.location`, `.date_posted`, `.is_remote` (Task 2).
- Produces:
  - `JobRecord` gains `location: str`, `date_posted: str`, `is_remote: bool | None`.
  - `mark_seen(search_id, board, board_job_id, *, title="", job_url="", location="", date_posted="", is_remote=None)`.

- [ ] **Step 1: Write the failing test**

In `tests/test_sqlite_store.py`, add:

```python
def test_jobs_table_stores_location_date_and_remote(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.mark_seen(
        sid, "linkedin", "j-1",
        title="Backend", job_url="https://ex/1",
        location="Cairo, Egypt", date_posted="2026-12-01", is_remote=True,
    )
    row = store.list_jobs(10, 0)[0]
    assert row.location == "Cairo, Egypt"
    assert row.date_posted == "2026-12-01"
    assert row.is_remote is True


def test_jobs_table_defaults_new_fields_when_absent(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.mark_seen(sid, "linkedin", "j-1")
    row = store.list_jobs(10, 0)[0]
    assert row.location == ""
    assert row.date_posted == ""
    assert row.is_remote is None


def test_jobs_table_migrates_new_columns(tmp_path):
    db = str(tmp_path / "old.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE criteria (
            id TEXT PRIMARY KEY, text TEXT NOT NULL, created_at REAL NOT NULL
        );
        CREATE TABLE searches (
            id TEXT PRIMARY KEY,
            criteria_id TEXT NOT NULL REFERENCES criteria (id),
            params_json TEXT NOT NULL,
            keywords_json TEXT NOT NULL DEFAULT '{}',
            enabled INTEGER NOT NULL DEFAULT 1,
            next_poll_at REAL NOT NULL DEFAULT 0.0,
            polled_once INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE jobs (
            id INTEGER NOT NULL,
            search_id TEXT NOT NULL REFERENCES searches (id),
            board TEXT NOT NULL,
            board_job_id TEXT NOT NULL,
            suitability TEXT NOT NULL DEFAULT 'UNKNOWN',
            title TEXT NOT NULL DEFAULT '',
            job_url TEXT NOT NULL DEFAULT '',
            decision_reason TEXT,
            PRIMARY KEY (search_id, board, board_job_id)
        );
        """
    )
    conn.execute("INSERT INTO criteria (id, text, created_at) VALUES ('c1', 'go', 0)")
    conn.execute(
        "INSERT INTO searches (id, criteria_id, params_json) VALUES ('s1', 'c1', ?)",
        (json.dumps(asdict(SearchParameters(["linkedin"], "go", "Cairo"))),),
    )
    conn.execute(
        "INSERT INTO jobs (id, search_id, board, board_job_id, title, job_url)"
        " VALUES (1, 's1', 'linkedin', 'j-1', 'Backend', 'https://ex/1')"
    )
    conn.commit()
    conn.close()

    store = SqliteStore(db)
    row = store.list_jobs(10, 0)[0]
    assert row.title == "Backend"
    assert row.location == ""
    assert row.date_posted == ""
    assert row.is_remote is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_sqlite_store.py::test_jobs_table_stores_location_date_and_remote -v`
Expected: FAIL (TypeError on `mark_seen` unexpected keyword, or missing attribute on `JobRecord`).

- [ ] **Step 3: Implement the store changes**

In `src/linkedin_job_checker/store.py`:
- Add `location: str`, `date_posted: str`, `is_remote: bool | None` to `JobRecord`.
- Extend `mark_seen`'s keyword-only params with `location: str = ""`, `date_posted: str = ""`, `is_remote: bool | None = None`.

In `src/linkedin_job_checker/sqlite_store.py`:
- Add to `_SCHEMA`'s `jobs` table: `location TEXT NOT NULL DEFAULT ''`, `date_posted TEXT NOT NULL DEFAULT ''`, `is_remote INTEGER`.
- Add a `_migrate_job_fields()` method (mirroring `_migrate_polled_once`) that `ALTER TABLE jobs ADD COLUMN` each missing column; call it in `__init__` after `_migrate_polled_once()`.
- Update `mark_seen` to insert the new columns (with `is_remote` stored as `0`/`1`/`NULL`).
- Update `list_jobs` to select and return the new columns.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_sqlite_store.py -v`
Expected: PASS (all store tests, including the existing `test_jobs_table_stores_title_link_and_decision_reason`).

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/store.py src/linkedin_job_checker/sqlite_store.py tests/test_sqlite_store.py
git commit -m "feat: persist location, date_posted, and is_remote in the jobs table"
```

---

### Task 4: Expose the new fields in the API

**Files:**
- Modify: `src/linkedin_job_checker/api.py` (`_job_payload`)
- Test: `tests/test_api.py`

**Interfaces:**
- Consumes: `from_tsid` (Task 1), `JobRecord.location/.date_posted/.is_remote` (Task 3).
- Produces: `GET /jobs` items gain `fetched_at`, `location`, `date_posted`, `is_remote`.

- [ ] **Step 1: Write the failing test**

In `tests/test_api.py`, add:

```python
def test_jobs_include_fetched_at_location_date_and_remote():
    store = SqliteStore(":memory:")
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.mark_seen(
        sid, "linkedin", "j-1",
        title="Backend", job_url="https://ex/1",
        location="Cairo, Egypt", date_posted="2026-12-01", is_remote=True,
    )
    store.set_suitability(sid, "j-1", "SUITABLE", reason="matches")
    server = _start(store)
    try:
        _, body = _get(server, "/jobs")
        job = body["jobs"][0]
        assert job["fetched_at"].endswith("Z")
        assert job["location"] == "Cairo, Egypt"
        assert job["date_posted"] == "2026-12-01"
        assert job["is_remote"] is True
    finally:
        server.shutdown()


def test_jobs_serialize_missing_new_fields_as_null():
    store = SqliteStore(":memory:")
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.mark_seen(sid, "linkedin", "j-1")  # no location/date/remote
    server = _start(store)
    try:
        _, body = _get(server, "/jobs")
        job = body["jobs"][0]
        assert job["location"] is None
        assert job["date_posted"] is None
        assert job["is_remote"] is None
    finally:
        server.shutdown()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_api.py::test_jobs_include_fetched_at_location_date_and_remote -v`
Expected: FAIL (KeyError on `job["fetched_at"]`).

- [ ] **Step 3: Implement `_job_payload` in `src/linkedin_job_checker/api.py`**

Add to the returned dict:
- `fetched_at`: `None` when `record.id == 0`, else an ISO-8601 UTC string built from `from_tsid(record.id)` milliseconds (use `datetime.datetime.fromtimestamp(ms / 1000, tz=datetime.timezone.utc).isoformat().replace("+00:00", "Z")`).
- `location`: `record.location or None`
- `date_posted`: `record.date_posted or None`
- `is_remote`: `record.is_remote` (already `None` when unknown).

Import `from_tsid` from `linkedin_job_checker.tsid` and `datetime`.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_api.py -v`
Expected: PASS (all API tests, including the existing `test_lists_jobs_with_string_ids_and_reasons` and `test_missing_data_serializes_null`).

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/api.py tests/test_api.py
git commit -m "feat: expose fetched_at, location, date_posted, and is_remote in the jobs API"
```

---

### Task 5: Thread the new fields through the scheduler

**Files:**
- Modify: `src/linkedin_job_checker/scheduler.py` (`poll_one`)
- Test: `tests/test_scheduler.py`

**Interfaces:**
- Consumes: `JobPosting.location/.date_posted/.is_remote` (Task 2), `mark_seen` new kwargs (Task 3).
- Produces: nothing new externally; `poll_one` passes the fields through on both the seed and judge paths.

- [ ] **Step 1: Write the failing test**

In `tests/test_scheduler.py`, add a test that a posting with location/date/remote is persisted after a poll:

```python
def test_poll_one_persists_location_date_and_remote():
    store = SqliteStore(":memory:")
    sid = _seed_search(store)
    store.mark_polled(sid)  # skip the seed path; go straight to judging
    posting = JobPosting(
        board="linkedin",
        board_job_id="j-1",
        title="Backend Engineer",
        company="Acme",
        job_url="https://jobs.example/1",
        company_url="https://acme.example",
        description="Go backend role",
        location="Cairo, Egypt",
        date_posted="2026-12-01",
        is_remote=True,
    )
    scraper = StubScraper([posting])
    llm = StubJudge((True, "matches"))
    notifier = StubNotifier()
    asyncio.run(poll_one(store, scraper, llm, notifier, sid, CRITERIA))
    row = store.list_jobs(10, 0)[0]
    assert row.location == "Cairo, Egypt"
    assert row.date_posted == "2026-12-01"
    assert row.is_remote is True
```

`StubJudge` takes `*verdicts: tuple[bool, str]` and `StubNotifier` is the bot stand-in (both already defined in this file).

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_scheduler.py::test_poll_one_persists_location_date_and_remote -v`
Expected: FAIL (assertion on `row.location`).

- [ ] **Step 3: Update `poll_one` in `src/linkedin_job_checker/scheduler.py`**

On both `mark_seen` calls (the seed path and the judge path), pass `location=posting.location`, `date_posted=posting.date_posted`, `is_remote=posting.is_remote`.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_scheduler.py -v`
Expected: PASS (all scheduler tests).

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/scheduler.py tests/test_scheduler.py
git commit -m "feat: persist location, date_posted, and is_remote through the scheduler"
```

---

### Task 6: Update the README API contract

**Files:**
- Modify: `README.md` (the "Audit API" section, response field list)

**Interfaces:**
- Consumes: the final API field list from Task 4.

- [ ] **Step 1: Update the response field list**

In `README.md`, the "Audit API" section's "Response" bullet currently lists `{ "id", "title", "link", "decision", "decision_reason" }`. Update it to include `fetched_at`, `location`, `date_posted`, and `is_remote`, and note that `fetched_at` is the scrape/fetch time (ISO-8601 UTC), `date_posted` is the posting date (`YYYY-MM-DD`), and `is_remote` is `true`/`false`/`null`.

- [ ] **Step 2: Commit**

```bash
git add README.md
git commit -m "docs: document the new jobs API fields"
```

---

### Task 7: Full verification

- [ ] **Step 1: Run the full suite**

Run: `uv run pytest -q`
Expected: all tests pass.

- [ ] **Step 2: Run lint and type checks**

Run: `uv run ruff check src tests && uv run mypy src`
Expected: no errors in `src`/`tests` (the pre-existing `jupiter/` notebook ruff errors are out of scope).

- [ ] **Step 3: Commit any remaining changes**

```bash
git add -A
git commit -m "chore: final verification for jobs API enrichment"
```
