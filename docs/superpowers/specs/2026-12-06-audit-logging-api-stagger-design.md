# Design: audit logging, judge reasons, jobs REST API, and staggered polls

Date: 2026-12-06

## Intent & why

LinkedIn is intermittently answering 429s while the other boards return few
or no postings for Middle East locations, and the owner cannot tell from the
Telegram messages alone whether the LLM judge is catching the right jobs or
silently dropping good ones (false negatives). This change makes the bot's
decisions observable and auditable, and reduces the startup scrape burst that
is the most likely trigger for LinkedIn rate limits.

It delivers four things:

1. Debug logging at each pipeline step (JobSpy results, new/unseen results,
   accepted vs. rejected counts).
2. The LLM judge's accept/reject reason is persisted per posting, not thrown
   away, and exposed.
3. A secured REST API that lists judged jobs — `title`, `id`, `link`,
   `decision`, `decision reason` — sorted by id descending, paginated.
4. Each search's first poll is staggered by a random 0–600 s offset so a batch
   of searches no longer scrapes back-to-back on creation/startup.

## Goals

- A human can audit every decision the judge made: see what was accepted and
  rejected, with the reason, and click through to the actual posting.
- Older rows (seeded before this change, which carry no title/link/reason)
  render as `N/A` rather than failures.
- The startup scrape burst is spread over up to 10 minutes without changing
  the steady-state poll schedule.

## Non-goals

- No change to *which* jobs get notified (at-most-once semantics, per-search
  and cross-search dedup are untouched).
- No admin commands in Telegram — the API is the only new read surface.
- No re-judging of historical postings; old rows are shown as-is (`N/A`).
- No change to JobSpy's call shape (still `site_name` list, `results_wanted`
  etc.); the rate-limit response stays the scheduler's existing exponential
  backoff.

## Constraints

- SQLite state, stdlib-only persistence (`sqlite3`, no ORM).
- The database may be recreated: the application is still in development, so
  a breaking schema change is acceptable rather than a forced in-place
  migration. (A cheap migration is still preferred where it costs nothing.)
- Single asyncio process already runs aiogram (bot) + the scheduler. The
  HTTP server must not run on the event loop; it gets its own thread.
- The `Store` protocol and its SQLite implementation are tested; the new
  columns must not break existing migrations or the in-memory test store.
- `python-jobspy==1.5.0` (locked) — a separate notebook concern, captured in
  the plan under verification.

## Approaches considered

### Persist decision + reason

- **(chosen)** Extend the `jobs` table with a generated `id` (a TSID — see
  below), plus `title` / `job_url` / `decision_reason` columns.
  `set_suitability` grows an optional `reason` argument; the scheduler passes
  the judge's reason. `mark_seen` stores title/link for every seen posting
  (seed and judge alike).

**Sortable id: a TSID.** A TSID is a 64-bit integer carrying a timestamp in
its high bits and a counter in its low bits, so numeric sort equals
chronological order. It has two representations: a **number** (the 64-bit
integer) and a **string** (a base-32 text form, like `0FXCD0Z6Z12345`).

- **In the DB**, `id` is stored as the **64-bit number** (`INTEGER`), so
  `ORDER BY id DESC` is a plain numeric descending sort.
- **In the API**, `id` is rendered as the **string** representation.

This is implemented stdlib-only (no copy of the TSID-HIP library needed): the
64-bit value is a monotonicity-guarded 42-bit Unix-millisecond timestamp
(`int(time.time() * 1000)`) in the high bits and a random 22-bit counter
(`secrets.randbits(22)`) in the low bits, combined into one non-negative
integer that fits SQLite's signed 64-bit `INTEGER`. A guard bumps the
timestamp past the last issued when two are minted in the same millisecond.
The string form is a Crockford base-32 encoding of that integer.
- Rejected alternative: a separate `postings` table keyed off the `jobs`
  dedup table. More tables, more joins, no benefit for a single-user audit —
  the `jobs` row is already one-per-posting and can carry the fields.

### REST API

- **(chosen)** Stdlib `http.server` (`ThreadingHTTPServer`) in its own thread,
  `GET /jobs`, secured by an `X-API-Key` header checked with constant-time
  comparison against `API_PASSWORD` from the environment. Matches the
  codebase's lean, stdlib-first style (the LLM client already uses
  `urllib`); no new dependencies.
- Rejected: FastAPI/uvicorn — cleaner pagination but adds runtime deps and a
  second event loop, disproportionate for one read-only endpoint.
- Rejected: query-param token — leaks passwords into logs/history; header is
  the safer default.

## The design

### 1. Schema (`sqlite_store._SCHEMA`)

`jobs` changes from:

```
(search_id, board, board_job_id, suitability)  PRIMARY KEY (search_id, board, board_job_id)
```

to add:

- `id INTEGER NOT NULL` — the TSID number (time-sortable; see above).
- `title TEXT NOT NULL DEFAULT ''`
- `job_url TEXT NOT NULL DEFAULT ''`
- `decision_reason TEXT` (nullable)

Empty/`NULL` values map to `N/A` at the API boundary, so pre-existing rows
(which have none of the new data) list with `title`/`link`/`reason` = `N/A`.
The composite `(search_id, board, board_job_id)` key stays as the dedup
primary key; `id` is a separate generated value used only for the API's
ordering. Because the database may simply be **recreated** during
development, a plain `CREATE TABLE` change is acceptable; where a migration
is still wanted, it mirrors `_migrate_polled_once` (deleted in the recreated
case) and back-fills existing rows with freshly generated ids, leaving
title/link/reason `NULL`/`''` so they read as `N/A`.

### 2. Store surface

- `mark_seen(search_id, board, board_job_id, *, title="", job_url="")`
  upserts, preserving an existing row's suitability/reason and filling
  title/link when previously empty (seeding happens before judging).
- `set_suitability(search_id, board_job_id, state, reason)` — `reason`
  persisted as `decision_reason`.
- New `list_jobs(limit, offset)` returns rows ordered by `id DESC`, as a
  small dataclass `JobRecord(id, title, job_url, decision, decision_reason)`
  (decision = `suitability`). The `id` held here is the TSID **number**; the
  API layer converts it to the string form before serializing. `Store`
  protocol gains the same methods. The TSID is minted in a new `tsid` module
  (stdlib `time` + `secrets`, monotonicity-guarded, Crockford base-32 string).

### 3. Scheduler

- `poll_one`:
  - after the scrape, `logger.info` "jobspy returned N postings for search S".
  - for each posting: keep the existing seen-anywhere/seen checks, then log a
    per-posting `accepted`/`rejected` line with the reason at `DEBUG`, and
    tally accepted/rejected. A final `logger.info` summarizes
    "accepted A, rejected R (skipped S already-seen)".
  - seed path calls `mark_seen(..., title=..., job_url=...)`; judge path
    calls `set_suitability(..., reason=...)` (no longer discards `_reason`).
- `run` and `poll_one` signatures are unchanged apart from passing
  title/link/reason through.

### 4. Staggered first polls

- `add_search` sets `next_poll_at = now + random.uniform(0, stagger_seconds)`
  instead of `0`. `now_fn` and the window are injectable for tests; the
  concrete store takes a `stagger_seconds` (default 600) and a `now_fn`
  (default `time.time`).
- On startup, before the scheduler loop, any enabled search whose
  `next_poll_at <= now` (i.e. past-due/`0` from an older database) is
  re-jittered to `now + random.uniform(0, stagger_seconds)`. New method
  `restagger_due(now)` on the store; called once in `main` before `run`.

### 5. Config

New env vars, all optional:

- `API_PASSWORD` — the fixed password for the jobs API. **Optional**: the
  auditing surface is an optional feature, so when this is unset the HTTP
  server is simply **not started** (no listener, no auth requirement) rather
  than failing startup. When set, the API runs and requires the matching
  `X-API-Key`.
- `API_PORT` — default `8080` (used only when `API_PASSWORD` is set).
- `STAGGER_SECONDS` — default `600`.

### 6. HTTP API

- `GET /jobs?limit=50&offset=0` — requires `X-API-Key` header (401 otherwise).
  Returns JSON `{ "jobs": [ { "id", "title", "link", "decision",
  "decision_reason" } ], "total": N }`, sorted by `id` (numeric) descending,
  newest-first. **`id` is serialized as the TSID string** (e.g.
  `"0FXCD0Z6Z12345"`), not the number. `limit` clamped to `[1, 200]`,
  `offset >= 0`. Empty/missing cells serialize `null`, which the client
  renders as `N/A`.
- Served by `ThreadingHTTPServer` in a daemon thread started in `main.py`
  beside the dispatcher + scheduler; shut down when the process exits.
  Started **only when `API_PASSWORD` is set**.

## What's left to the builder

- Exact migration function shape for the `jobs` `id` rebuild.
- Log line wording and levels.
- Serialization details of the JSON envelope (the field list above is the
  contract; `decision` values are `SUITABLE`/`NOT_SUITABLE`/`UNKNOWN`).
- Test specifics for store, scheduler logging, stagger, and the API handler.

## Approved choices (from the conversation)

- API framework: stdlib `http.server` in its own thread.
- Auth: `X-API-Key` header, constant-time comparison; `API_PASSWORD` optional
  — no server started when it is unset.
- Posting id: a TSID — 64-bit number in the DB, string in the API (no
  auto-increment).
- Store title/link for **every** seen posting; old rows render `N/A`.
- Database may be recreated during development; no forced migration needed.
- Rate-limit fix: option (a) — stagger first polls, no per-search tasks.
