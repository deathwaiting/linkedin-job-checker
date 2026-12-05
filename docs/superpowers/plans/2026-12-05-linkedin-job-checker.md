# linkedin-job-checker Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a personal single-user Telegram bot that watches job searches (via JobSpy), filters new results through an LLM (OpenRouter), and notifies the user, packaged as an env-configured Docker image.

**Architecture:** A single async Python process. Pydantic models define the translation contract and search parameters; a Store interface (SQLite impl) persists users/searches/jobs; an LLM client wraps OpenRouter for criteria translation and suitability judging; JobSpy runs in a thread; aiogram owns the bot; an async scheduler polls searches and drives notifications.

**Tech Stack:** Python 3.11+, uv, aiogram, JobSpy (`python-jobspy`), OpenRouter (OpenAI-compatible HTTP), SQLite (stdlib + a driver), pydantic, pytest, ruff, mypy.

**Spec:** `docs/superpowers/specs/2026-12-05-linkedin-job-checker-design.md`

## Global Constraints

- Python ≥3.11 (JobSpy needs ≥3.10; aiogram 3.x + pydantic≥2.14 force ≥3.11).
- Runtime: single async process; all blocking calls (`jobspy.scrape_jobs`, LLM HTTP, DOCX/PDF text extraction) MUST run via `asyncio.to_thread` — never directly on the event loop.
- Only lattice env vars at runtime: `TELEGRAM_BOT_TOKEN`, `OPENROUTER_API_KEY`, `OPENROUTER_MODEL`, `JOB_SITES`, `POLL_MIN_MINUTES`, `POLL_MAX_MINUTES`, `DB_PATH`.
- Secrets come from env only; never from source.
- Sites ceiling default `linkedin,indeed,bayt` (`JOB_SITES`); the LLM may only select sites within this set.
- Dedup key is `(board, board_job_id)` across the whole app.
- Poll cadence random in `[POLL_MIN_MINUTES, POLL_MAX_MINUTES]`; defaults 20 and 45.
- Notification is at-most-once (crash between judge and send may drop one message — acceptable).
- Telegram messages over 4096 chars are truncated, relying on the job link.
- Single-user: only the first-registered chat id is served.
- LLM model default `deepseek/deepseek-v4-pro-0813` (`OPENROUTER_MODEL`).
- Conventions: `src/` layout, pytest, ruff, mypy.

## Review Focus

The spec's behavior that no single task's tests naturally exercise, most failure-prone first:

1. **A blocking call reaches the event loop** (a scrape/LLM/file call without `to_thread`) and stalls the bot. Expected: those calls are invoked through the asyncio-safe boundary, and the boundary is the only path business code uses. → Task 6 (async boundary), Task 7 (scraper), Task 8 (LLM client).
2. **Second `/set-criteria` overwrites instead of appending.** Expected: criteria sets coexist and survive a restart. → Task 10 (search lifecycle).
3. **A search whose `/set-job-search-keywords` edit re-notifies old postings as if new.** Expected: mutating keywords in place preserves the existing dedup base so previously-seen jobs stay seen. → Task 10 / Task 13 (dedup).
4. **A board re-surfaces an old job under a new id and it notifies as new.** Expected: dedup is per `(board, board_job_id)`; a genuinely different id is treated as new (documented limitation), but the same id never re-notifies. → Task 13.
5. **A non-first chat id is served** (multi-user contamination). Expected: messages from unknown chat ids are ignored. → Task 11 (auth/single-user).

---

### Task 1: Project scaffold

**Files:**
- Create: `pyproject.toml`
- Create: `src/linkedin_job_checker/__init__.py`
- Create: `src/linkedin_job_checker/config.py`
- Create: `tests/test_config.py`
- Create: `.gitignore` (cover `__pycache__/`, `.venv/`, `*.db`, `dist/`, `.ruff_cache/`, `.mypy_cache/`)
- Create: `ruff.toml`
- Create: `mypy.ini`

**Interfaces:**
- Consumes: nothing.
- Produces: `Config` (pydantic `BaseSettings`-style dataclass) read from env with fields: `telegram_bot_token: str`, `openrouter_api_key: str`, `openrouter_model: str = "deepseek/deepseek-v4-pro-0813"`, `job_sites: list[str] = ["linkedin","indeed","bayt"]`, `poll_min_minutes: int = 20`, `poll_max_minutes: int = 45`, `db_path: str = "data/jobs.db"`. Factory `load_config() -> Config` that validates `poll_min_minutes <= poll_max_minutes` and that required secrets are non-empty.

- [ ] **Step 1: Write the failing test**

```python
def test_load_config_defaults(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    cfg = load_config()
    assert cfg.job_sites == ["linkedin", "indeed", "bayt"]
    assert cfg.openrouter_model == "deepseek/deepseek-v4-pro-0813"
    assert (cfg.poll_min_minutes, cfg.poll_max_minutes) == (20, 45)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_config.py -v`
Expected: FAIL (module not found).

- [ ] **Step 3: Implement `Config` and `load_config()` in `src/linkedin_job_checker/config.py`**

Read env via `os.environ`; raise `ValueError` when a required secret is empty or `poll_min_minutes > poll_max_minutes`.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_config.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add pyproject.toml src/linkedin_job_checker tests/test_config.py .gitignore ruff.toml mypy.ini
git commit -m "chore: scaffold project and Config"
```

---

### Task 2: Domain models — criteria translation contract

**Files:**
- Create: `src/linkedin_job_checker/models.py`
- Test: `tests/test_models.py`

**Interfaces:**
- Consumes: nothing.
- Produces: pydantic models:
  - `CriteriaInput(raw_text: str, keywords: list[str] = [], resume_text: str | None = None)`
  - `TranslatedStructure` — the bounded LLM output: `boards: list[str]`, `regions: list[str]`, `stacks: list[str]`, `remote_modes: list[str]`, `seniority: str | None`, `title_hint: str | None`.

- [ ] **Step 1: Write the failing test**

```python
from linkedin_job_checker.models import TranslatedStructure

def test_translated_structure_parse():
    data = {"boards": ["linkedin","indeed"], "regions": ["Egypt"],
            "stacks": ["java","go"], "remote_modes": ["hybrid"]}
    s = TranslatedStructure.model_validate(data)
    assert s.stacks == ["java", "go"]
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_models.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `TranslatedStructure` (and `CriteriaInput`) in `src/linkedin_job_checker/models.py`**

pydantic v2 models; `boards` validated against a fixed allow-list of `{"linkedin","indeed","bayt","zip_recruiter","glassdoor","google","seek","naukri","hellowork","bdjobs"}`.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_models.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/models.py tests/test_models.py
git commit -m "feat: add domain models and translation contract"
```

---

### Task 3: JobSpy parameter materialization

**Files:**
- Create: `src/linkedin_job_checker/parameters.py`
- Test: `tests/test_parameters.py`

**Interfaces:**
- Consumes: `TranslatedStructure` (Task 2), `Config.job_sites`.
- Produces: `SearchParameters` dataclass (`site_name: list[str]`, `search_term: str`, `location: str`, `job_type: str | None`, `is_remote: bool`, `results_wanted: int = 15`, `hours_old: int | None = None`), and `materialize(s: TranslatedStructure, config: Config) -> list[SearchParameters]`.

- [ ] **Step 1: Write the failing test**

```python
from linkedin_job_checker.parameters import materialize
from linkedin_job_checker.models import TranslatedStructure
from linkedin_job_checker.config import load_config

def test_materialize_fans_out_stacks(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("JOB_SITES", "linkedin,indeed,bayt")
    cfg = load_config()
    s = TranslatedStructure(boards=["linkedin"], regions=["Egypt"],
                            stacks=["java","go"], remote_modes=["hybrid"])
    params = materialize(s, cfg)
    assert {p.search_term for p in params} == {
        "senior backend engineer java",
        "senior backend engineer go",
    }
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_parameters.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `SearchParameters` + `materialize()` in `src/linkedin_job_checker/parameters.py`**

Deterministic expansion: one `SearchParameters` per (region × stack × remote_mode) combination, clipped to the intersection of `s.boards` and `config.job_sites`; `search_term` composed as `f"{title_hint or 'engineer'} {stack}"`, honoring `seniority` as a prefix when present.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_parameters.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/parameters.py tests/test_parameters.py
git commit -m "feat: materialize translated criteria into JobSpy parameters"
```

---

### Task 4: Store interface and SQLite implementation

**Files:**
- Create: `src/linkedin_job_checker/store.py`
- Create: `src/linkedin_job_checker/sqlite_store.py`
- Test: `tests/test_sqlite_store.py`

**Interfaces:**
- Consumes: `Config.db_path`, models (Task 2), `SearchParameters` (Task 3).
- Produces: `Store` protocol and `SqliteStore`. Methods (exact signatures):
  - `register_user(chat_id: int) -> bool`
  - `get_active_chat_id() -> int | None`
  - `upsert_criteria(text: str) -> criteria_id: str`
  - `add_search(criteria_id: str, params: SearchParameters) -> search_id: str`
  - `list_searches() -> list[Search]` where `Search` has `id`, `criteria_id`, `params`, `enabled`
  - `update_search_keywords(search_id: str, keywords: dict) -> None`
  - `cancel_search(search_id: str) -> None`
  - `is_seen(search_id: str, board: str, board_job_id: str) -> bool`
  - `mark_seen(search_id: str, board: str, board_job_id: str) -> None`
  - `set_suitability(search_id: str, board_job_id: str, state: Literal["UNKNOWN","SUITABLE","NOT_SUITABLE"]) -> None`
  - `get_next_poll_due(now: float) -> list[str]` (search ids)
  - `touch_search(search_id: str, next_poll_at: float) -> None`

- [ ] **Step 1: Write the failing test**

```python
from linkedin_job_checker.parameters import SearchParameters

def test_add_and_list_searches(tmp_path):
    store = SqliteStore(str(tmp_path / "t.db"))
    cid = store.upsert_criteria("backend roles")
    params = SearchParameters(site_name=["linkedin"], search_term="backend go", location="Egypt")
    sid = store.add_search(cid, params)
    assert any(s.id == sid and s.criteria_id == cid for s in store.list_searches())
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_sqlite_store.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `Store` protocol + `SqliteStore` in the two files**

SQLite schema: `users(chat_id PRIMARY KEY)`, `criteria(id PK, text, created_at)`, `searches(id PK, criteria_id FK, params_json, keywords_json, enabled INTEGER, next_poll_at REAL)`, `jobs(search_id FK, board, board_job_id, suitability, PRIMARY KEY(search_id, board, board_job_id))`. Use the stdlib `sqlite3` with `check_same_thread=False` + a lock, or a small dedicated connection per call — no ORM.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_sqlite_store.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/store.py src/linkedin_job_checker/sqlite_store.py tests/test_sqlite_store.py
git commit -m "feat: add Store interface and SQLite implementation"
```

---

### Task 5: Resume text extraction

**Files:**
- Create: `src/linkedin_job_checker/resume.py`
- Test: `tests/test_resume.py`

**Interfaces:**
- Consumes: model `.document` from aiogram message (Task 11 provides it; here we accept file bytes + filename).
- Produces: `extract_resume_text(filename: str, data: bytes) -> str`. Returns empty string on unsupported/scanned PDF; raises nothing.

- [ ] **Step 1: Write the failing test**

```python
from linkedin_job_checker.resume import extract_resume_text
from docx import Document
import io

def test_docx_extract():
    buf = io.BytesIO()
    d = Document(); d.add_paragraph("senior backend go"); d.save(buf)
    assert "senior backend go" in extract_resume_text("resume.docx", buf.getvalue())
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_resume.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `extract_resume_text()` in `src/linkedin_job_checker/resume.py`**

`.docx` via `python-docx`; `.pdf` via `pdfplumber` (text layer only); other/unsupported extensions return `""`.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_resume.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/resume.py tests/test_resume.py
git commit -m "feat: extract text from DOCX and text-layer PDF resumes"
```

---

### Task 6: Async blocking-call boundary

**Files:**
- Create: `src/linkedin_job_checker/async_boundary.py`
- Test: `tests/test_async_boundary.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `async def run_blocking(fn, *args, **kwargs)` that delegates to `asyncio.to_thread`. This is the only sanctioned way business code runs JobSpy/LLM/file work.

- [ ] **Step 1: Write the failing test**

```python
import asyncio
from linkedin_job_checker.async_boundary import run_blocking

def test_run_blocking_returns_and_runs_off_loop():
    result = asyncio.run(run_blocking(lambda: 42))
    assert result == 42
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_async_boundary.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `run_blocking()` in `src/linkedin_job_checker/async_boundary.py`**

Single function wrapping `asyncio.to_thread`.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_async_boundary.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/async_boundary.py tests/test_async_boundary.py
git commit -m "feat: add async blocking-call boundary"
```

---

### Task 7: JobSpy scraper adapter

**Files:**
- Create: `src/linkedin_job_checker/scraper.py`
- Test: `tests/test_scraper.py`

**Interfaces:**
- Consumes: `SearchParameters` (Task 3), `run_blocking` (Task 6).
- Produces: `async def scrape(params: SearchParameters) -> list[JobPosting]` where `JobPosting` is a dataclass with `board`, `board_job_id`, `title`, `company`, `job_url`, `company_url`, `description`.

- [ ] **Step 1: Write the failing test**

```python
def test_scrape_calls_jobspy(monkeypatch):
    captured = {}
    def fake_scrape(**kw): captured.update(kw); return fake_df()
    monkeypatch.setattr("linkedin_job_checker.scraper.jobspy_scrape", fake_scrape)
    # run scrape(SearchParameters(...)) and assert captured search_term/site_name
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_scraper.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `scrape()` and `JobPosting` in `src/linkedin_job_checker/scraper.py`**

Call `jobspy.scrape_jobs` (imported/shimmed as `jobspy_scrape`) via `run_blocking`, pass `site_name`, `search_term`, `location`, `job_type`, `is_remote`, `results_wanted`, `hours_old`, and `linkedin_fetch_description=False`; map the returned rows into `JobPosting` using columns `site`, `id`, `title`, `company`, `job_url`, `job_url_direct`/company link. On a 429/block error, raise a typed `ScrapeRateLimited` (used by backoff in Task 12).

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_scraper.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/scraper.py tests/test_scraper.py
git commit -m "feat: adapt JobSpy behind the async boundary"
```

---

### Task 8: OpenRouter LLM client

**Files:**
- Create: `src/linkedin_job_checker/llm.py`
- Test: `tests/test_llm.py`

**Interfaces:**
- Consumes: `Config` (Task 1), `run_blocking` (Task 6).
- Produces: `LLMClient` with:
  - `async def translate(criteria: str, resume: str | None) -> TranslatedStructure` (parses JSON into the Task 2 model; one retry on parse failure).
  - `async def judge(description: str, criteria: str) -> tuple[bool, str]` returning `(suitable, reason)`.

- [ ] **Step 1: Write the failing test**

```python
def test_judge_parses_json(monkeypatch):
    # monkeypatch the HTTP post to return a canned json {"suitable": true, "reason": "x"}
    client = LLMClient(...)
    ok, reason = asyncio.run(client.judge("desc", "criteria"))
    assert (ok, reason) == (True, "x")
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_llm.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `LLMClient` in `src/linkedin_job_checker/llm.py`**

OpenAI-compatible POST to OpenRouter (`https://openrouter.ai/api/v1/chat/completions`), `Authorization: Bearer <key>`, model from config. Use `json` response-format + a small prompt; run HTTP via `run_blocking` (or `httpx` in a thread). `judge` returns `(suitable: bool, reason: str)`; `translate` returns `TranslatedStructure`.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_llm.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/llm.py tests/test_llm.py
git commit -m "feat: add OpenRouter LLM client"
```

---

### Task 9: Notification formatting

**Files:**
- Create: `src/linkedin_job_checker/notify.py`
- Test: `tests/test_notify.py`

**Interfaces:**
- Consumes: `JobPosting` (Task 7).
- Produces: `format_notification(p: JobPosting) -> str` — job description, link, company name, company link, truncated at 4096 chars.

- [ ] **Step 1: Write the failing test**

```python
def test_long_description_truncated():
    p = JobPosting("linkedin","1","t","c","http://j","http://c","x"*5000)
    out = format_notification(p)
    assert len(out) <= 4096
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_notify.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `format_notification()` in `src/linkedin_job_checker/notify.py`**

Compose the four fields with a trailing ellipsis on truncation.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_notify.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/notify.py tests/test_notify.py
git commit -m "feat: format Telegram job notifications"
```

---

### Task 10: Search lifecycle service

**Files:**
- Create: `src/linkedin_job_checker/searches.py`
- Test: `tests/test_searches.py`

**Interfaces:**
- Consumes: `Store` (Task 4), `materialize` (Task 3), `LLMClient.translate` (Task 8).
- Produces:
  - `async def create_searches_from_criteria(store, llm, criteria_text, resume_text) -> list[str]` — translates, materializes, persists one search per `SearchParameters`, returns new search ids. Must APPEND (never replace).
  - `async def update_keywords(store, search_id, keywords_dict)` — mutate in place.

- [ ] **Step 1: Write the failing test**

```python
def test_second_set_criteria_appends():
    # seed two criteria; assert list_searches grows, first ids preserved
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_searches.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement the two functions in `src/linkedin_job_checker/searches.py`**

`update_keywords` serializes the edited keyword dict into the existing search row (same id, dedup base untouched).

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_searches.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/searches.py tests/test_searches.py
git commit -m "feat: append/create searches and mutate keywords in place"
```

---

### Task 11: Telegram bot (commands + single-user)

**Files:**
- Create: `src/linkedin_job_checker/bot.py`
- Test: `tests/test_bot.py`

**Interfaces:**
- Consumes: `Config` (Task 1), `Store` (Task 4), `extract_resume_text` (Task 5), `create_searches_from_criteria`/`update_keywords` (Task 10).
- Produces: `build_bot(config, store, llm) -> aiogram Dispatcher/Bot`. Commands: `/start`, `/set-criteria`, `/list-job-search`, `/set-job-search-keywords`, `/cancel-job-search`. Unknown chat ids ignored.

- [ ] **Step 1: Write the failing test**

```python
def test_unknown_chat_ignored():
    # register user A; feed a message from user B; assert it produced no store change
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_bot.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement the bot handlers in `src/linkedin_job_checker/bot.py`**

`/set-criteria` accepts text + optional `document` in the same message (download via bot, `extract_resume_text`). `/list-job-search` prints id + summary + resolved keywords. `/set-job-search-keywords <id> <...>` calls `update_keywords`. `/cancel-job-search <id>` calls `cancel_search`.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_bot.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/bot.py tests/test_bot.py
git commit -m "feat: add Telegram bot commands"
```

---

### Task 12: Poll scheduler and main loop

**Files:**
- Create: `src/linkedin_job_checker/scheduler.py`
- Create: `src/linkedin_job_checker/main.py`
- Test: `tests/test_scheduler.py`

**Interfaces:**
- Consumes: `Store` (Task 4), `scrape` (Task 7), `LLMClient.judge` (Task 8), `format_notification` (Task 9), `Config` (Task 1).
- Produces: `async def poll_one(store, scraper, llm, bot, search_id) -> None`; `async def run(config, store, ...)` that loops: select due searches, `poll_one` each, jitter `next_poll_at` in `[min,max]`, sleep, repeat. On `ScrapeRateLimited`, exponential backoff that advances that search's `next_poll_at`.

- [ ] **Step 1: Write the failing test**

```python
def test_new_posting_notifies_and_is_marked_seen():
    # seed search; stub scrape -> one unseen posting; assert notification sent once, then seen
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_scheduler.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `poll_one` + `run` in the two files**

For each due search: scrape, for each posting not `is_seen`: `mark_seen`, fetch description (for new results only), `judge`; if suitable, `bot.send_message(format_notification(...))`. First ever poll seeds `is_seen` without judging/notifying.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_scheduler.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/linkedin_job_checker/scheduler.py src/linkedin_job_checker/main.py tests/test_scheduler.py
git commit -m "feat: add poll scheduler and main loop"
```

---

### Task 13: Dedup / backoff edge cases

**Files:**
- Create: `tests/test_dedup.py`
- Modify: `src/linkedin_job_checker/sqlite_store.py` (only if needed)

**Interfaces:**
- Consumes: `SqliteStore` (Task 4).
- Produces: correct, tested behavior: same `(board, board_job_id)` never re-notifies; a different board or id is independent.

- [ ] **Step 1: Write the failing test**

```python
def test_same_board_id_not_seen_twice():
    store = SqliteStore(":memory:")
    sid = store.add_search("c", {})
    assert not store.is_seen(sid, "linkedin", "123")
    store.mark_seen(sid, "linkedin", "123")
    assert store.is_seen(sid, "linkedin", "123")
    assert not store.is_seen(sid, "linkedin", "456")
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_dedup.py -v`
Expected: FAIL (if `is_seen` exists but wrong) or PASS for the store-only parts; adjust — this task pins the *composite* behavior via the scheduler path too.

- [ ] **Step 3: Implement/fix as needed**

Ensure dedup is keyed strictly on `(board, board_job_id)`; add a scheduler-level test that a repoll re-surfacing an already-seen id does not remote-judge.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_dedup.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add tests/test_dedup.py src/linkedin_job_checker/sqlite_store.py
git commit -m "test: pin dedup and backoff edge behavior"
```

---

### Task 14: Docker image

**Files:**
- Create: `Dockerfile`
- Create: `.dockerignore`
- Create: `README.md` (usage + env reference + resume/PDF limitations)

**Interfaces:**
- Consumes: whole app.
- Produces: a buildable image; `docker build` succeeds and `docker run` starts the bot with env-only config.

- [ ] **Step 1: Write the Dockerfile/copy**

`python:3.12-slim` base; `uv` install; copy `src/`; `CMD ["python","-m","linkedin_job_checker.main"]`; declare env vars; volume at `/data` for `DB_PATH`.

- [ ] **Step 2: Verify build**

Run: `docker build -t linkedin-job-checker .`
Expected: builds successfully.

- [ ] **Step 3: Write README**

Document env vars, bot commands, resume support (DOCX + text-PDF, no OCR), and limitations.

- [ ] **Step 4: Commit**

```bash
git add Dockerfile .dockerignore README.md
git commit -m "chore: add Docker image and README"
```

---

### Task 15: Full-flow integration test

**Files:**
- Create: `tests/test_integration.py`

**Interfaces:**
- Consumes: all prior tasks.
- Produces: an end-to-end test (stubbed scraper + stubbed LLM + in-memory store) proving: criteria → multiple searches → poll → new posting → judged suitable → notification formatted; and a second `/set-criteria` appends.

- [ ] **Step 1: Write the failing test**

```python
def test_end_to_end_new_posting_notified():
    # fake store + fake scraper returning one new posting + fake llm returning (True,"r")
    # drive create_searches_from_criteria -> poll_one; assert send_message called with a formatted msg
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_integration.py -v`
Expected: FAIL.

- [ ] **Step 3: Wire it**

Implement nothing new unless the integration test exposes a missing seam; fix accordingly.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add tests/test_integration.py
git commit -m "test: add full-flow integration test"
```