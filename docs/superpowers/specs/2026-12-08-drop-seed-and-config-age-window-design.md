# Drop first-poll seeding; configurable posting age window

Date: 2026-12-08
Status: approved (chat, 2026-12-08)

## Intent

The first-poll "silent seed" in `poll_one` exists to stop a newly added
search from dumping the whole board on the user. With two other flood
guards now in place — a client-side posting-age filter and the LLM
suitability gate — an initial burst of 10–20 suitable recent postings is
acceptable, and the seed branch only complicates the scrape path. Remove
it; make the hardcoded 3-day age window configurable.

Also fix, as agreed in chat:

- The age filter currently compares `JobPosting.date_posted` (an ISO
  ``YYYY-MM-DD`` string, or ``""``) against a float epoch → ``TypeError``
  on every poll (suite is red at baseline). Parse dates properly.
- Stale comments claiming a 1–3 s inter-scrape pace (constants are
  30–60 s).
- The pace sleep fires after the *last* due search of a cycle too; it
  should only sit *between* scrapes.

## Goals / non-goals

- Goals: single scrape path in `poll_one`; age window tunable via env;
  suite green; dedup invariants unchanged.
- Non-goals: changing dedup semantics, judge/notify stages, JobSpy call
  parameters (`hours_old` stays as-is — server-side filter remains),
  removing the ``polled_once`` DB column/migration (kept for existing
  databases; only the read/write methods go away).

## Design

### Config

- `DEFAULT_MAX_POSTING_AGE_DAYS = 3` in `config.py`.
- New frozen-dataclass field `Config.max_posting_age_days: int`, read
  from env `POSTING_MAX_AGE_DAYS` via `_read_int`.

### Scheduler

- `poll_one(store, scraper, search_id, *, max_posting_age_days=...)`
  loses the `has_polled` branch: every poll filters by age, skips seen
  postings (local + cross-search, incl. their mark-seen/mark-judged
  UNKNOWN side effects), inserts the rest PENDING. Docstrings updated;
  module docstring's seeding paragraph rewritten.
- Age filter: parse `date_posted` with `date.fromisoformat`; keep when
  `posted >= today - timedelta(days=max_posting_age_days)`. Empty or
  unparseable dates are **kept** (never silently lose real jobs; boards
  like Indeed often lack exact dates — JobSpy's `hours_old` still scopes
  them server-side). Dropped count logged as today.
- `run` passes `config.max_posting_age_days`; pace sleep moves between
  items only; comments say 30–60 s.

### Store

- Remove `has_polled` / `mark_polled` from the `Store` protocol and
  `SqliteStore`. Leave the `polled_once` schema + migration untouched.

## Approaches considered

- *Scheduler-only bypass* (keep dormant store API): rejected — dead
  state contradicts "this part complicates the logic".
- *Full schema drop of `polled_once`*: rejected — churns migrations for
  zero benefit; SQLite tolerates an unused column.

## Test changes

- Rewrite/remove seeding tests in `test_scheduler.py`, `test_dedup.py`,
  `test_integration.py`, `test_pipeline.py`; add age-filter unit tests
  (recent kept, old dropped, undated kept, custom window) and config
  default/env tests. Pace tests assert the 30–60 s bounds and the
  no-trailing-pace behaviour.

## Left to the builder

Exact test renames, log wording, helper placement.
