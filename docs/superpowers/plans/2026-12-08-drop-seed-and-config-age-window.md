# Drop seed + configurable age window Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Remove the first-poll silent-seed branch from `poll_one`, make the posting-age filter window configurable (default 3 days) with correct ISO-date parsing, and fix the inter-scrape pacing nits.

**Architecture:** Four small sequential tasks against the existing three-stage scheduler: config knob first, then the (currently broken) age filter gets real date parsing, then seeding is deleted everywhere including the store API, finally pacing/comments. Each task leaves the suite greener than it found it (baseline is RED at `scheduler.py:147`, `TypeError: str >= float`).

**Tech Stack:** Python 3.11+, pytest via `uv run pytest`, SQLite store (unchanged schema).

**Spec:** `docs/superpowers/specs/2026-12-08-drop-seed-and-config-age-window-design.md`

## Global Constraints

- Env var name: `POSTING_MAX_AGE_DAYS`; dataclass field `max_posting_age_days`; constant `DEFAULT_MAX_POSTING_AGE_DAYS = 3`.
- Postings whose `date_posted` is `""` or unparseable are KEPT (never silently lose real jobs).
- Keep the `polled_once` DB column and its migration; only remove the `has_polled`/`mark_polled` methods.
- Dedup semantics (local `is_seen`, cross-search `is_seen_anywhere` + mark-seen/mark-judged-UNKNOWN side effects) are unchanged.
- Run everything with `uv run pytest` / `uv run ruff check` / `uv run mypy`.

## Review Focus

- Empty/garbage `date_posted` (Indeed-style boards) → posting survives the filter; pinned in Task 2.
- Boundary: posting dated exactly `N` days ago is kept, `N+1` days is dropped; pinned in Task 2.
- `run` must actually forward `config.max_posting_age_days` to the scrape; pinned in Task 2 via a `run` test with a non-default window.
- A brand-new search's first poll now notifies suitable in-window postings (intended behavior change); pinned in Task 3 by rewriting the seeding tests.
- Existing databases carrying the unused `polled_once` column still open and work; covered by existing store tests staying green in Task 3.

---

### Task 1: Config knob `POSTING_MAX_AGE_DAYS`

**Files:**
- Modify: `src/linkedin_job_checker/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces: `Config.max_posting_age_days: int` (default `3`), `DEFAULT_MAX_POSTING_AGE_DAYS = 3`, env `POSTING_MAX_AGE_DAYS` read via `_read_int`. Consumed by Task 2.

- [ ] **Step 1: Write the failing tests** in `tests/test_config.py`:

```python
def test_max_posting_age_days_defaults_to_three(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    assert load_config().max_posting_age_days == 3

def test_max_posting_age_days_env_override(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("POSTING_MAX_AGE_DAYS", "7")
    assert load_config().max_posting_age_days == 7
```

- [ ] **Step 2: Run** `uv run pytest tests/test_config.py -v` → FAIL (AttributeError).
- [ ] **Step 3: Implement** in `config.py`: constant next to the other defaults, field after `stagger_seconds`, `max_posting_age_days=_read_int("POSTING_MAX_AGE_DAYS", DEFAULT_MAX_POSTING_AGE_DAYS)` in `load_config`.
- [ ] **Step 4:** `uv run pytest tests/test_config.py -v` → PASS.
- [ ] **Step 5: Commit** `feat: configurable posting age window (POSTING_MAX_AGE_DAYS)`.

### Task 2: Real age filter in `poll_one` (+ `run` wiring)

**Files:**
- Modify: `src/linkedin_job_checker/scheduler.py` (`poll_one` signature/filter, `run` call site)
- Test: `tests/test_scheduler.py`

**Interfaces:**
- Consumes: `DEFAULT_MAX_POSTING_AGE_DAYS` (Task 1).
- Produces: `poll_one(store, scraper, search_id, *, max_posting_age_days: int = DEFAULT_MAX_POSTING_AGE_DAYS) -> int`; module-level helper `_posted_within(date_text: str, cutoff: datetime.date) -> bool` (True when unparseable/empty).

- [ ] **Step 1: Write the failing tests** (add to `tests/test_scheduler.py`; use `_posting()`-style fixtures with `date_posted=(datetime.date.today() - datetime.timedelta(days=N)).isoformat()`):
  - `test_old_postings_are_filtered_out`: mixed board (1 day old, 10 days old, undated) → only the two kept ones end up pending/notified; caplog contains "filtered out 1 old postings".
  - `test_age_window_boundary_is_inclusive`: posting dated exactly `max_posting_age_days` days ago kept; same test with `max_posting_age_days=1` and a 2-day-old posting → dropped.
  - `test_run_forwards_configured_age_window`: `run` with `_config()`-style config patched to `max_posting_age_days=1`, scraper returns a 2-day-old posting → `store.pending_jobs(search_id) == []`.
- [ ] **Step 2: Run** `uv run pytest tests/test_scheduler.py -v` → FAIL (current filter raises TypeError / ignores the kwarg).
- [ ] **Step 3: Implement**: replace the `time.time()` threshold comparison with
  `cutoff = datetime.date.today() - datetime.timedelta(days=max_posting_age_days)` and
  `_posted_within` as specified above (try/except `ValueError` around `date.fromisoformat` → keep). Keep the two existing `logger.info` lines' shape. `run` calls `poll_one(..., max_posting_age_days=config.max_posting_age_days)`.
- [ ] **Step 4:** targeted tests PASS; then full `uv run pytest -q` — the pre-existing TypeError failures in dedup/integration/scheduler tests must all be gone (they used undated postings, which the new filter keeps).
- [ ] **Step 5: Commit** `fix: parse ISO dates in the posting age filter; wire configured window through run`.

### Task 3: Delete the seeding branch and the polled-once store API

**Files:**
- Modify: `src/linkedin_job_checker/scheduler.py` (drop `has_polled` branch + docstring paragraphs, module docstring)
- Modify: `src/linkedin_job_checker/store.py` (remove `has_polled`/`mark_polled` from protocol)
- Modify: `src/linkedin_job_checker/sqlite_store.py` (remove the two methods; keep schema/migration)
- Test: `tests/test_scheduler.py`, `tests/test_dedup.py`, `tests/test_integration.py`, `tests/test_pipeline.py`

**Interfaces:**
- Consumes: Task 2's `poll_one`.
- Produces: single-path `poll_one`; `Store` protocol without `has_polled`/`mark_polled`.

- [ ] **Step 1: Rewrite tests first.**
  - `test_scheduler.py`: delete every `store.mark_polled(...)` setup line and the `pytest.raises` seeding-retry specifics; replace `test_first_poll_seeds_silently` with `test_first_poll_inserts_and_notifies` (two postings → both judged once, both notified once); replace `test_first_poll_rate_limited_keeps_seeding_on_retry` with `test_first_poll_rate_limited_inserts_nothing` (raises `ScrapeRateLimited`, `pending_jobs == []`); delete `test_empty_first_poll_does_not_count_as_seeded` and `test_failing_first_scrape_does_not_count_as_seeded`; rename `test_seed_poll_stores_title_and_link` → `test_first_poll_stores_title_and_link` asserting the row's title/url and that it sits in `pending_jobs` (no `UNKNOWN` verdict anymore); update the module docstring ("seeding" wording out).
  - `test_dedup.py`: drop `mark_polled` lines; `test_repoll_of_seeded_id_never_judges_or_notifies` → one judge call and one notification across three polls (rename to `test_repoll_of_known_id_never_rejudges`); in `test_same_id_on_a_new_board_is_judged_again` the linkedin posting is now judged+notified on poll 1, so allow two `(True, "matches")` verdicts and expect sends accordingly.
  - `test_integration.py`: poll 1 of `test_end_to_end_new_posting_notified` now judges+notifies `java-41` — restructure the three-poll narrative around that (poll 1 → java-41 notified; poll 2 adds java-42 → notified; poll 3 → no new calls/sends); drop the `has_polled` assertion.
  - `test_pipeline.py`: drop `mark_polled` lines only.
- [ ] **Step 2: Run** `uv run pytest tests/test_scheduler.py tests/test_dedup.py tests/test_integration.py tests/test_pipeline.py -v` → FAIL (seed branch still swallows first polls; `has_polled` still exists).
- [ ] **Step 3: Implement**: delete the `if not store.has_polled(...)` block in `poll_one` (keeping the age filter and the unseen-posting loop); rewrite the affected docstrings (module header paragraph about seeding, `poll_one` Raises section); remove `has_polled`/`mark_polled` from `store.py` protocol and `sqlite_store.py`. Grep for any remaining `mark_polled|has_polled` references outside the schema/migration and clean stragglers (e.g. README/session docs wording is out of scope; code is not).
- [ ] **Step 4:** those four files PASS, then full `uv run pytest -q` green; `uv run ruff check src tests` and `uv run mypy` clean.
- [ ] **Step 5: Commit** `refactor: drop first-poll seeding and the polled-once store API`.

### Task 4: Pacing between searches only + stale comments

**Files:**
- Modify: `src/linkedin_job_checker/scheduler.py` (`run` loop, `_PACE_*` comment, `run` docstring)
- Test: `tests/test_scheduler.py`

**Interfaces:**
- Produces: `run` sleeps `_pace_seconds()` only *between* due searches of one cycle (none after the last); comments/docstrings say 30–60 s.

- [ ] **Step 1: Rewrite the failing tests first** — import `_PACE_MIN_SECONDS, _PACE_MAX_SECONDS` and replace hard-coded `1.0 <= p <= 3.0` bounds:
  - `test_rate_limited_search_backs_off_exponentially_without_notify`: one due search per cycle → `sleeps.count(_IDLE_SLEEP_SECONDS) == 2` and NO pace sleeps at all.
  - `test_run_paces_scrapes_within_a_burst`: two due searches → exactly ONE sleep total, within `[_PACE_MIN_SECONDS, _PACE_MAX_SECONDS]`, and `_IDLE_SLEEP_SECONDS not in sleeps`; fix the "(1–3 seconds)" comment.
- [ ] **Step 2:** run the two tests → FAIL (old code paces after every search incl. last, and tests still expect the wrong count/bounds).
- [ ] **Step 3: Implement**: capture `due = store.get_next_poll_due(now)` once; pace only when `index < len(due) - 1`; update the `_PACE_MIN_SECONDS` comment and the `run` docstring sentence to 30–60 s.
- [ ] **Step 4:** targeted tests PASS; full `uv run pytest -q`, `uv run ruff check`, `uv run mypy` green.
- [ ] **Step 5: Commit** `fix: pace scrapes between searches only; refresh stale pace comments`.
