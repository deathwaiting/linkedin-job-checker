# Design: enrich the jobs API with fetch time, location, posting time, and remote/onsite

Date: 2026-12-06

## Intent & why

The audit API (`GET /jobs`) currently returns only `id`, `title`, `link`,
`decision`, and `decision_reason`. The owner wants to audit *when* a posting
was fetched and *where/when/remote* the posting itself is, so the API should
also return the fetch timestamp (from the TSID), the job location, the job
posting date, and whether it is remote.

## Goals

- `GET /jobs` returns four new fields per job: `fetched_at`, `location`,
  `date_posted`, and `is_remote`.
- `fetched_at` is derived from the existing TSID `id` — no new data is
  captured for it.
- `location`, `date_posted`, and `is_remote` are captured from JobSpy at
  scrape time and persisted, so they survive restarts and are available to
  the API without re-scraping.

## Non-goals

- No change to *which* jobs get notified (at-most-once semantics, per-search
  and cross-search dedup are untouched).
- No backfill of historical rows: pre-existing rows have no location/posting
  time/remote data, and those fields serialize as `null` (rendered `N/A`),
  exactly as `title`/`link`/`reason` already do.
- No re-scraping or re-judging of historical postings.
- No change to JobSpy's call shape or the scheduler's backoff.

## Constraints

- SQLite state, stdlib-only persistence (`sqlite3`, no ORM).
- The `Store` protocol and its SQLite implementation are tested; new columns
  must not break existing migrations or the in-memory test store.
- `python-jobspy==1.5.0` (locked). Its DataFrame columns are `location`
  (already a display string), `date_posted` (a `datetime.date`), and
  `is_remote` (`bool | None`).

## Approaches considered

### Fetch timestamp

- **(chosen)** Add a `from_tsid(tsid) -> int` helper to `tsid.py` that shifts
  the 42-bit timestamp back out of the high bits (the inverse of `new_tsid`),
  returning Unix milliseconds. The API layer converts that to an ISO-8601 UTC
  string (`2026-12-06T14:30:00.123Z`).
- Rejected: storing a separate `fetched_at` column — redundant, since the
  TSID already carries the timestamp; a second column could drift from the id.

### Location / posting time / remote

- **(chosen)** Extend the `JobPosting` dataclass with `location: str`,
  `date_posted: str`, and `is_remote: bool | None`; `_to_posting` reads the
  JobSpy columns (`location`, `date_posted`, `is_remote`). Persist them in
  three new `jobs` columns, threaded through `mark_seen` and `list_jobs`.
- Rejected: a separate `postings` table — more joins for no benefit; the
  `jobs` row is already one-per-posting.

## The design

### 1. `tsid.py`

Add `from_tsid(tsid: int) -> int` returning the Unix-millisecond timestamp
encoded in the high 42 bits (`tsid >> _TIMESTAMP_SHIFT`).

### 2. Scraper (`scraper.py`)

`JobPosting` gains three fields (all defaulted so existing constructions in
tests and callers keep working):

- `location: str = ""`
- `date_posted: str = ""` (ISO `YYYY-MM-DD`, or `""` when unknown)
- `is_remote: bool | None = None`

`_to_posting` maps JobSpy's `location` (string), `date_posted` (a `date`,
rendered `.isoformat()`), and `is_remote` (bool/None) into these fields.

### 3. Schema (`sqlite_store._SCHEMA`)

`jobs` gains three nullable columns:

- `location TEXT NOT NULL DEFAULT ''`
- `date_posted TEXT NOT NULL DEFAULT ''`
- `is_remote INTEGER` (nullable; `0`/`1`/`NULL`)

A migration mirrors `_migrate_polled_once`: `ALTER TABLE jobs ADD COLUMN ...`
for each missing column, so existing databases are upgraded in place. Old rows
keep `''`/`NULL`, which the API renders as `null`.

### 4. Store surface

- `mark_seen(..., *, title="", job_url="", location="", date_posted="",
  is_remote=None)` — stores the new fields on insert only (same
  preserve-existing semantics as title/link).
- `JobRecord` gains `location: str`, `date_posted: str`, `is_remote: bool |
  None`.
- `list_jobs` selects and returns the new columns.

### 5. Scheduler

`poll_one` passes `location`, `date_posted`, and `is_remote` through to
`mark_seen` on both the seed path and the judge path.

### 6. HTTP API (`api.py`)

`_job_payload` adds:

- `fetched_at`: ISO-8601 UTC string from `from_tsid(record.id)`, or `null`
  when the id is `0`.
- `location`: `record.location or None`
- `date_posted`: `record.date_posted or None`
- `is_remote`: `record.is_remote` (already `None` when unknown)

## What's left to the builder

- Exact migration function shape (mirror `_migrate_polled_once`).
- Test specifics for `from_tsid`, scraper mapping, store round-trip, and the
  API payload.

## Approved choices (from the conversation)

- `is_remote` as `true`/`false`/`null` (faithful to JobSpy; no invented
  "onsite" vs "hybrid" distinction).
- `date_posted` as an ISO date string (`YYYY-MM-DD`), `null` when unknown.
- `fetched_at` as an ISO-8601 UTC string, `null` when the id is `0`.
- No backfill of historical rows.
