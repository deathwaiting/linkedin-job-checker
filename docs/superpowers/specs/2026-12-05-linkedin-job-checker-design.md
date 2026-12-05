# Design — `linkedin-job-checker`

Date: 2026-12-05
Status: approved

## Intent and why

A small, personal, single-user utility that watches a set of job searches and
pings the user over Telegram when a *new, suitable* job posting appears. The
user describes what they want in natural language once; the tool translates
that into structured job-board searches, polls those searches periodically,
and filters results through an LLM before notifying.

This replaces an earlier design that logged into LinkedIn and scraped a user's
*saved* searches. That path was dropped because automating LinkedIn login is
fragile and risky; it was replaced with JobSpy, which scrapes job boards'
public/guest search APIs without credentials.

## Goals

- Accept free-form job criteria over Telegram (`/set-criteria`).
- Optionally accept an attached resume (DOCX or text-layer PDF) in the same
  message as `/set-criteria`, as extra context for translation.
- Translate criteria into **multiple JobSpy search-parameter sets** via an LLM.
- Poll each parameter set on a randomized schedule (20–45 minutes).
- Persist a search's known results and detect **only new postings**.
- For new postings, fetch the full description and ask the LLM to judge
  suitability against the user's criteria.
- Send suitable postings to Telegram with: job description, job link,
  company name, company link.
- Run as a single container, configured entirely via environment variables.

## Non-goals

- Multi-user / multi-account support.
- Any credential-based LinkedIn login or session management.
- Scheduled delivery or bulk history UI (no web dashboard).
- Scraping scale beyond a few searches per user (low volume by design).

## Anti-goals

- Aggressive scraping that risks the host IP or violates boards' terms.
- Storing any job-board credential.
- Hardcoding the LLM provider or model inside business logic.

## Constraints

- Language: **Python 3.11+** (JobSpy requires ≥3.10; aiogram 3.x + pydantic≥2.14 force the ≥3.11 floor).
- Job search: **JobSpy** (`python-jobspy`), MIT-licensed, actively maintained.
- Bot transport: **Telegram Bot API** via **aiogram**.
- LLM: **OpenRouter** API (key + model name injected via env).
- Storage: **SQLite now**, behind a store interface that permits a later
  **Firestore** (or other cloud store) swap without touching business logic.
- Distribution: a **Docker image**; configuration via env only.
- Runtime model: **single async process**; `asyncio` event loop; every
  blocking JobSpy/LLM/file call is run via `asyncio.to_thread`.
- Package manager: **uv** (`pyproject.toml`, `src/` layout, pytest, ruff, mypy).

## Approaches considered

### A. Single async Python service (chosen)

One process owns the Telegram bot, the scheduler, the JobSpy calls, and the LLM
calls. `asyncio` event loop; blocking calls isolated via `asyncio.to_thread`.

- Pros: one language, one image, simplest deploy.
- Cons: scrape latency and bot responsiveness share a process; requires
  discipline to never call blocking code directly on the loop.

### B. Bot process + dedicated scrape worker process

Same image, two roles (`bot`, `worker`) sharing SQLite; worker drains a `jobs`
table. Rejected: more moving parts than a personal tool justifies.

### C. JobSpy behind a separate sidecar / MCP service

Rejected: overkill for one user; abstraction cost > value.

### D. Threaded (Java/Go-style) single process

Rejected by preference: the user chose async over threading, and within async,
A over B.

## Decisions

- **Approach A** (async single process).
- **Translation contract is "B" (structure-only).** The LLM returns bounded,
  structured fields (boards, regions, stack keywords, remote modes, seniority,
  title hint). Python deterministically materializes these into JobSpy
  parameter sets / `search_term` strings. The LLM never invents keyword text.
- **Sites default** `linkedin, indeed, bayt` via `JOB_SITES`; the LLM may
  select among/within boards per search, with `JOB_SITES` as the ceiling.
- **Single LLM model** (default `deepseek/deepseek-v4-pro-0813`, `OPENROUTER_MODEL`)
  for both translation and suitability judging.
- **Description fetch only for new results** (detail lookup per new posting,
  not on every poll), to minimize board requests.
- **Poll cadence** random in **[20, 45] minutes** via `POLL_MIN_MINUTES` /
  `POLL_MAX_MINUTES`.
- **Secrets / config via env:** `TELEGRAM_BOT_TOKEN`, `OPENROUTER_API_KEY`,
  `OPENROUTER_MODEL`, `JOB_SITES`, `POLL_MIN_MINUTES`, `POLL_MAX_MINUTES`,
  `DB_PATH`.

## Bot commands

| Command | Behavior |
|---|---|
| `/start` | Register chat id, greet. |
| `/set-criteria` | NL criteria text; optionally a DOCX or text-layer PDF resume attached in the same message. Fans out to multiple search jobs. |
| `/list-job-search` | List active searches: id + human summary + the resolved keywords/parameters actually used (for debugging). |
| `/set-job-search-keywords` | Explicitly edit/override a search's keywords, by id, mutating it in place. |
| `/cancel-job-search` | Cancel one search by id. No cancel-all. |

## Lifecycle / identity semantics

- Repeated `/set-criteria` calls **append** independent criteria sets (they
  coexist; "set" does not mean "replace").
- One criteria may fan out to multiple searches. Each search has a stable id.
- `/set-job-search-keywords` mutates the existing search in place (same id).

## Resume files

- DOCX: full support via `python-docx`.
- PDF: text-layer extraction only via `pdfplumber`; **no OCR in v1** — scanned
  PDFs are documented as unsupported.
- Extracted text is passed to the LLM translation step as extra context.

## Behavior details (builder-settled, recorded as calls)

- Dedup key is `(board, board_job_id)`.
- First poll of a search seeds the dedup table silently (no notification
  flood); only subsequent unseen postings notify.
- Suitability enum: `UNKNOWN`, `SUITABLE`, `NOT_SUITABLE`; LLM forced to a
  single JSON field (`{"suitable": bool, "reason": str}`).
- Notification is **at-most-once**: a crash after judging but before the
  Telegram send may lose that one message; accepted.
- Telegram messages over 4096 chars are truncated and rely on the job link.
- On 429/rate-limit: exponential backoff per search, advancing that search's
  next-poll time; no global hot retries; log-and-continue.
- Single-user enforcement: chat ids other than the first-registered one are
  ignored/rejected.
- LLM structured-output parsing failures retry once, then surface a friendly
  Telegram error.

## Left to the builder

- Package/module layout inside `src/`.
- Storage interface (repository pattern) and SQLite schema:
  `users`, `searches` (criteria + parameter sets), `jobs` (dedup keys,
  suitability state).
- The JobSpy parameter-set dataclass the materialization step fills.
- The LLM client abstraction (`translate_criteria`, `judge_suitability`).
- The Telegram bot commands and notification formatting.
- Scheduler: persistent `next_poll_at` per search, randomized within the
  window, DB-backed so polls survive restarts.
- Dedup / "new result" logic keyed on `(board, board_job_id)`.
- Graceful 429/backoff handling.