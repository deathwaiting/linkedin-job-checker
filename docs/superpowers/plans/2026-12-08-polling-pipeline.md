# Polling pipeline Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the pipeline's two `asyncio.Event` wake-ups with fixed-interval polling — the judge and notify loops sweep the store every `STAGE_POLL_SECONDS` (default 30) seconds, all three loops run permanently — after fixing the store misuse that keeps the baseline suite red.

**Architecture:** Four sequential tasks. First remove the `poll_one`/store mismatch (`mark_judged("PENDING")`) so the suite goes green, then add the config knob, then rewrite the three scheduler loops as polling loops **together with their only caller** (`main.py` — they ship in one commit so every commit is shippable), then operator docs. `judge_pending`/`notify_pending`/`poll_one` stage functions and the store are untouched (except the Task 1 line removal).

**Tech Stack:** Python 3.11+, asyncio, stdlib SQLite store (no schema change), pytest via `uv run pytest`, ruff, mypy strict (`uv run mypy src`).

**Spec:** `docs/superpowers/specs/2026-12-08-polling-pipeline-design.md`

## Global Constraints

- Env var name: `STAGE_POLL_SECONDS`; dataclass field `stage_poll_seconds: int`; constant `DEFAULT_STAGE_POLL_SECONDS = 30`; read via `_read_int`; `load_config` raises `ValueError` (message names `STAGE_POLL_SECONDS`) when the value is `< 1`.
- One interval shared by the judge and notify loops.
- Scrape cadence, exponential backoff, pacing, and jitter are unchanged; dedup and judge/notify stage semantics are unchanged; no new `asyncio.Event` anywhere; `should_stop`/`sleep_fn` stay injectable.
- The working tree holds unrelated in-flight debug logging in `scheduler.py` (`judge_pending`, `judge_loop`, and a `judge_wake.set()` move in `run`). Keep the still-relevant lines; lines that reference the removed events disappear with the rewrite. Task 1 stages only its own hunk; the in-flight hunks ride along in Task 3's commit.
- Run everything with `uv run pytest` / `uv run ruff check` / `uv run mypy src`.

## Review Focus

- Misconfigured interval (`STAGE_POLL_SECONDS=0` or negative) → startup fails with a clear error instead of a spinning loop; pinned in Task 2.
- Pending work left by a previous process (restart) → the first sweep judges/sends it without waiting a full interval; pinned in Task 3.
- Sweeps on an empty store (bot starts before any search exists) → loops sweep cleanly with zero searches, no errors; pinned in Task 3.
- LLM failure mid-sweep → the posting stays `PENDING` and is retried on the next sweep; the loop lives on; pinned in Task 3 (stage-level containment already pinned by existing tests).
- `run` must no longer reference or signal any event, with its scrape cadence/backoff unchanged; pinned in Task 3 by the updated `run` tests.

---

### Task 1: Baseline fix — remove `mark_judged("PENDING")` from `poll_one`

**Files:**
- Modify: `src/linkedin_job_checker/scheduler.py` (`poll_one`, insert loop)

**Interfaces:**
- Consumes: nothing.
- Produces: `poll_one` (signature unchanged); new rows keep the schema defaults `judge_state='PENDING'`, `suitability='UNKNOWN'` so `Store.pending_jobs` picks them up. Tasks 2–4 assume a green suite. (mypy currently flags this exact call: `scheduler.py:184: Argument 4 to "mark_judged" ... incompatible type "Literal['PENDING']"`.)

- [ ] **Step 1: Confirm the red baseline.** Run `uv run pytest -q` → `20 failed, 186 passed`; every failure is a "nothing pending / nothing notified" assertion in `test_scheduler.py`, `test_pipeline.py`, `test_dedup.py`, `test_integration.py`.
- [ ] **Step 2: Remove the misuse.** In `poll_one`'s insert loop, delete the line `store.mark_judged(search_id, posting.board, posting.board_job_id, "PENDING")`. Keep `store.mark_seen(...)` — its INSERT creates the row already at `judge_state='PENDING'` (schema default). Adjust the comment above it to say the row enters the judge queue as `PENDING` via the schema default. Touch nothing else in the file — the in-flight debug-logging hunks stay.
- [ ] **Step 3: Verify.** `uv run pytest -q` → all green (`206 passed`); `uv run mypy src` → clean (the error above was the only one). If any failure remains, STOP and re-investigate — do not stack fixes. (`uv run ruff check` stays red on one in-flight over-long debug line until Task 3 — expected.)
- [ ] **Step 4: Commit only this hunk.** The working tree holds the unrelated in-flight debug-logging hunks in the same file: `git add -p src/linkedin_job_checker/scheduler.py`, staging ONLY the `poll_one` hunk (the one deleting the `mark_judged` line); answer `n` to the debug-logging hunks elsewhere. Verify `git diff --cached` shows just the removal, then `git commit -m "fix: stop poll_one from clobbering the judge queue"`. `git status` must still show the debug-logging hunks as unstaged.

### Task 2: Config knob `STAGE_POLL_SECONDS`

**Files:**
- Modify: `src/linkedin_job_checker/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces: `Config.stage_poll_seconds: int` (default `30`), `DEFAULT_STAGE_POLL_SECONDS = 30` beside the other defaults, env `STAGE_POLL_SECONDS` via `_read_int`, `< 1` → `ValueError` in `load_config`. Consumed by Task 3's wiring.

- [ ] **Step 1: Write the failing tests** in `tests/test_config.py` (same style as the `max_posting_age_days` tests):

```python
def test_stage_poll_seconds_defaults_to_thirty(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    assert load_config().stage_poll_seconds == 30


def test_stage_poll_seconds_env_override(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("STAGE_POLL_SECONDS", "15")
    assert load_config().stage_poll_seconds == 15


@pytest.mark.parametrize("bad", ["0", "-5"])
def test_non_positive_stage_poll_seconds_raises(monkeypatch, bad):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("STAGE_POLL_SECONDS", bad)
    with pytest.raises(ValueError, match="STAGE_POLL_SECONDS"):
        load_config()
```

- [ ] **Step 2: Run** `uv run pytest tests/test_config.py -v` → FAIL (`AttributeError` / no validation).
- [ ] **Step 3: Implement** in `config.py`: `DEFAULT_STAGE_POLL_SECONDS = 30` after `DEFAULT_MAX_POSTING_AGE_DAYS`; field `stage_poll_seconds: int = DEFAULT_STAGE_POLL_SECONDS` after `max_posting_age_days`; in `load_config`, `stage_poll_seconds=_read_int("STAGE_POLL_SECONDS", DEFAULT_STAGE_POLL_SECONDS)` followed by a `< 1` guard raising `ValueError(f"STAGE_POLL_SECONDS ({value}) must be a positive number of seconds")` — same shape as the existing `POLL_MIN_MINUTES`/`POLL_MAX_MINUTES` check.
- [ ] **Step 4:** `uv run pytest tests/test_config.py -v` → PASS; full `uv run pytest -q` green.
- [ ] **Step 5: Commit** `feat: configurable judge/notify poll interval (STAGE_POLL_SECONDS)`.

### Task 3: Polling loops + `main` wiring (one shippable commit)

**Files:**
- Modify: `src/linkedin_job_checker/scheduler.py` (`run`, `judge_loop`, `notify_loop`, module docstring; wrap the in-flight over-long debug line in `judge_pending`)
- Modify: `src/linkedin_job_checker/main.py` (`_amain`, module docstring)
- Test: `tests/test_scheduler.py`, `tests/test_pipeline.py`

**Interfaces:**
- Consumes: `Config.stage_poll_seconds` (Task 2).
- Produces:
  - `run(config: Config, store: Store, scraper: Scraper, *, should_stop=None, now_fn=time.time, sleep_fn=asyncio.sleep) -> None` — no event parameter, signals nothing.
  - `judge_loop(store: Store, llm: Judge, *, poll_seconds: float, should_stop=None, sleep_fn=asyncio.sleep) -> None` — loop: sweep `judge_pending` over all searches → check `should_stop` → `await sleep_fn(poll_seconds)`. First sweep runs before any sleep.
  - `notify_loop(store: Store, bot: Notifier, *, poll_seconds: float, should_stop=None, sleep_fn=asyncio.sleep) -> None` — same shape with `notify_pending`.

- [ ] **Step 1: Rewrite the existing `run` tests first.** In `tests/test_scheduler.py`, drop the `judge_wake = asyncio.Event()` setup and argument from the five `run(...)` tests (`test_run_scrapes_jitters_and_inserts_pending`, `test_rate_limited_search_backs_off_exponentially_without_notify`, `test_failing_search_is_not_hot_retried`, `test_run_paces_scrapes_within_a_burst`, `test_run_forwards_configured_age_window`) and delete every `judge_wake.is_set()` assertion plus its comment. In `tests/test_pipeline.py`: rename `test_run_scrape_loop_signals_wakeup_and_stops` → `test_run_inserts_pending_and_stops`, drop the event setup/assertion, and rewrite the module docstring ("Each loop is driven by an ``asyncio.Event``..." → the loops poll on a fixed interval).
- [ ] **Step 2: Add the new loop tests** in `tests/test_pipeline.py` (the orchestration module; reuse its `Judge`/`Notifier` stubs and hoist its nested `Sleeps` recorder to module level as the `sleep_fn`):
  - `test_judge_loop_sweeps_pending_without_waiting`: seed a search, `store.mark_seen(search_id, "linkedin", "j-1", title="Backend", company="Acme", job_url="u")` (defaults to `PENDING`); run `judge_loop(store, judge, poll_seconds=30.0, should_stop=lambda: next(stops), sleep_fn=...)` with `stops = iter([False, True])` → the posting is judged on the FIRST sweep (`judge.calls == [("Backend at Acme", CRITERIA)]`, no longer pending) and `sleeps == [30.0]` (one sleep, then the stop check ends the loop).
  - `test_notify_loop_sends_without_waiting`: seed a search; `mark_seen` + `mark_judged(..., "SUITABLE", "matches")`; same drive → `notifier.sent == [format_notification(...)]` and `sleeps == [30.0]`.
  - `test_loops_sweep_an_empty_store_cleanly`: no searches at all; each loop with `should_stop=lambda: True` → returns without raising, no judge calls, no sends, `sleeps == []` (stop check fires before the first sleep).
  - `test_judge_loop_retries_failed_judges_next_sweep`: a judge stub that raises on its first call and returns `(True, "matches")` after, recording every call (small custom stub — the module `Judge` runs out of verdicts instead); `stops = iter([False, False, True])` → the loop survives the contained failure, the stub recorded exactly 2 calls (the failing sweep 1 + the retry sweep 2), the posting is judged and out of `pending_jobs`, and `sleeps == [30.0, 30.0]`.
- [ ] **Step 3: Run** `uv run pytest tests/test_scheduler.py tests/test_pipeline.py -v` → FAIL (loops still take/require events; `run` still takes `judge_wake`).
- [ ] **Step 4: Implement** in `scheduler.py`:
  - `run`: drop the `judge_wake` parameter and all `inserted_any` bookkeeping (including the in-flight `judge_wake.set()` hunk); backoff, jitter, pacing, and idle sleep are byte-for-byte unchanged.
  - `judge_loop`/`notify_loop`: new signatures above; body `while True: sweep → should_stop check → sleep`. Keep the in-flight `logger.debug("searches to judge: %s", ...)` in `judge_loop`; drop the `judge_wake`-specific debug line; `notify_loop` may mirror the debug. Keep the in-flight `judge_pending` debug logging, but wrap its over-long line (`logger.debug("judging %d pending postings for search %s", len(pending), search_id)`) so ruff passes.
  - Module docstring: the stages are polling loops on `poll_seconds`, not event-driven; remove the `judge_wake`/`notify_wake` references.
- [ ] **Step 5: Wire `main.py`.** In `_amain`: delete `judge_wake`/`notify_wake` and the coordination comment; the gather becomes `dispatcher.start_polling(bot)`, `run(config, store, scrape)`, `judge_loop(store, llm, poll_seconds=config.stage_poll_seconds)`, `notify_loop(store, notifier, poll_seconds=config.stage_poll_seconds)`. Update the module docstring ("event-driven judge and notify loops" → polling loops sweeping every `STAGE_POLL_SECONDS`).
- [ ] **Step 6: Verify.** `uv run pytest -q` green; `grep -rn "asyncio.Event\|judge_wake\|notify_wake" src/` → no matches; `uv run ruff check src tests` and `uv run mypy src` clean.
- [ ] **Step 7: Commit** `refactor: judge/notify loops poll on a fixed interval instead of wake events` — this commit also carries the preserved in-flight debug logging in `judge_pending`/`judge_loop`; that is expected.

### Task 4: Operator docs (README, Dockerfiles)

**Files:**
- Modify: `README.md` (config table)
- Modify: `Dockerfile`, `Dockerfile.debug` (ENV blocks)

**Interfaces:**
- Consumes: `STAGE_POLL_SECONDS` (Task 2). No code changes; verification only.

- [ ] **Step 1: README** — add the row after `STAGGER_SECONDS`: `| STAGE_POLL_SECONDS | no | 30 | How often the judge and notify loops sweep the store for pending work, in seconds. Startup fails on a non-positive value. |`
- [ ] **Step 2: Dockerfiles** — append `STAGE_POLL_SECONDS="30"` to the ENV block in BOTH `Dockerfile` and `Dockerfile.debug` (keep the backslash-continuation style).
- [ ] **Step 3: Verify.** `uv run pytest -q` green; `uv run ruff check src tests` and `uv run mypy src` clean.
- [ ] **Step 4: Commit** `docs: document STAGE_POLL_SECONDS (README, Dockerfiles)`.