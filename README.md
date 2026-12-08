# linkedin-job-checker

A personal, single-user Telegram bot that watches job boards for you.
It scrapes your configured job searches on a randomized schedule (via
[JobSpy](https://pypi.org/project/python-jobspy/)), filters each new posting
through an LLM ([OpenRouter](https://openrouter.ai/)), and sends one Telegram
message per posting that matches your criteria.

One async process runs everything:

- **Bot loop** — aiogram long polling; serves the five commands below.
- **Scheduler loop** — every enabled search is polled with a random delay
  between `POLL_MIN_MINUTES` and `POLL_MAX_MINUTES`: scrape → dedup against
  the SQLite store → judge unseen postings via the LLM → notify on a match.
  The very first poll of a new search only records what is already on the
  board — it never dumps the whole board on you.
- **Backoff** — when a board answers with a rate limit (HTTP 429), that
  search backs off exponentially: one poll window, doubling per consecutive
  failure, capped at 24 hours. Any other per-search failure (a scrape,
  Telegram, or store error) is logged and backed off the same way; the loop
  keeps running. An LLM judge failure on one posting is logged and skipped —
  that posting is retried on the next poll and the rest of the batch still
  goes out. Scrapes within one cycle are spaced 1–3 seconds apart, so a
  burst of due searches never hammers the boards back-to-back.

## Run it

Build the image and start the bot:

```bash
docker build -t linkedin-job-checker .
docker run -d --name job-checker \
  -e TELEGRAM_BOT_TOKEN='123456:ABC-DEF...' \
  -e OPENROUTER_API_KEY='sk-or-v1-...' \
  -v job-checker-data:/data \
  linkedin-job-checker
```

Configuration is env-only: pass the two required secrets with `-e` (or
`--env-file`), plus any of the tuning variables below. All state —
registration, searches, dedup history — lives in one SQLite file under
`/data`, so a named volume keeps it across restarts. Without the two
secrets the process exits immediately with a clear error.

## Configuration

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | **yes** | — | Bot token from [@BotFather](https://t.me/BotFather). |
| `OPENROUTER_API_KEY` | **yes** | — | OpenRouter API key; used for both translation and judging. |
| `OPENROUTER_MODEL` | no | `deepseek/deepseek-v4-pro-0813` | OpenRouter model id for both LLM calls. |
| `OPENROUTER_API_BASE` | no | `https://openrouter.ai/api/v1` | Base URL for the OpenRouter API (e.g. a proxy or gateway). |
| `JOB_SITES` | no | `linkedin,indeed,bayt` | Comma-separated boards the bot may scrape; the LLM's board picks are clipped to this list. |
| `POLL_MIN_MINUTES` | no | `20` | Lower bound of the randomized poll interval, in minutes. |
| `POLL_MAX_MINUTES` | no | `45` | Upper bound. Startup fails if the minimum exceeds the maximum. |
| `DB_PATH` | no | `data/jobs.db` (`/data/jobs.db` in the image) | SQLite state file. |
| `API_PASSWORD` | no | *(empty)* | Fixed password for the optional audit API. When empty, the API is not started. |
| `API_USERNAME` | no | `admin` | Username for the audit API's HTTP Basic auth. |
| `API_PORT` | no | `8080` | Port for the audit API (only used when `API_PASSWORD` is set). |
| `STAGGER_SECONDS` | no | `600` | Upper bound of the random delay applied to each search's first poll, spreading a batch out so it does not hit the boards back-to-back. |
| `STAGE_POLL_SECONDS` | no | `30` | How often the judge and notify loops sweep the store for pending work, in seconds. Startup fails on a non-positive value. |
| `LOG_LEVEL` | no | `INFO` | Root logger level (a stdlib level name, e.g. `DEBUG`, `INFO`, `WARNING`, `ERROR`); unrecognised values fall back to `INFO`. |

Recognized boards: `linkedin`, `indeed`, `bayt`, `zip_recruiter`,
`glassdoor`, `google`, `seek`, `naukri`, `hellowork`, `bdjobs`.

## Bot commands

| Command | Effect |
| --- | --- |
| `/start` | Register the sending chat as the bot's owner. The first chat wins; every other chat is silently ignored. |
| `/set-criteria <text>` | Create job searches from your criteria text, optionally with a resume attached to the same message. Append-only: existing searches are never changed or deleted. Each message creates at most 10 searches (identical parameter sets are merged). With neither text nor attachment, the bot replies with a usage hint; an LLM/network failure gets a short friendly reply. |
| `/list-job-search` | List every search: id, enabled/cancelled state, and resolved parameters. |
| `/set-job-search-keywords <search-id> <keywords>` | Edit one search's scrape keywords. The text after the id becomes the new `search_term` verbatim — e.g. `/set-job-search-keywords <id> senior backend golang` — or `key=value` tokens override individual fields (`search_term=golang hours_old=24`; `true`/`false` → bool, digits → int; values may not contain spaces). The next poll scrapes with the edited keywords. Dedup history is kept, so jobs already notified are never re-notified. `site_name` (the boards) is not overridable. |
| `/cancel-job-search <search-id>` | Disable a search. Its dedup history is kept, so jobs it already notified about can never be re-notified. |

## Audit API

An optional, read-only HTTP API lists every job the bot has seen, with the
judge's verdict and reason, so you can audit for false negatives. It is
enabled only when `API_PASSWORD` is set; without it, no listener starts.

```
GET /jobs?limit=50&offset=0

curl -u admin:$API_PASSWORD http://localhost:8080/jobs
```

- **Auth** — HTTP Basic: username `API_USERNAME` (default `admin`), password
  `API_PASSWORD`, compared in constant time. Missing or wrong credentials
  return `401` with a `WWW-Authenticate: Basic` challenge, so any browser —
  desktop or mobile — shows its native login popup (the username appears in
  the dialog text) and keeps the credentials for the session. Opening any
  URL on the port triggers the challenge.
- **Response** — `{ "jobs": [ { "id", "title", "link", "decision",
  "decision_reason", "fetched_at", "location", "date_posted",
  "is_remote" } ], "total": N }`, sorted by `id` descending
  (newest first). `decision` is `SUITABLE`, `NOT_SUITABLE`, or `UNKNOWN`
  (a posting that was scraped but never judged). `fetched_at` is the time
  the posting was first recorded (ISO-8601 UTC, derived from the TSID
  `id`; `null` when the id is `0`); `location` is the posting's location;
  `date_posted` is the posting date (`YYYY-MM-DD`); `is_remote` is
  `true`/`false`/`null`.
- **Pagination** — `limit` is clamped to `[1, 200]` (default `50`); `offset`
  defaults to `0`.
- **`N/A` data** — postings recorded before this feature have no title,
  link, reason, location, posting date, or remote flag; those fields
  serialize as `null` (render them as `N/A`).

## Resumes

`/set-criteria` accepts a resume attached to the same message; its extracted
text becomes extra context for the LLM alongside your criteria text.

- `.docx` — paragraph text via python-docx.
- `.pdf` — **text layer only**, via pdfplumber (pages joined with newlines).
- **No OCR**: a scanned/image-only PDF yields an empty string and
  contributes nothing. Unsupported extensions and malformed files also
  yield an empty string instead of an error.

## Notifications

One message per suitable posting: the job link first (so truncation can
never cut it), then `title @ company`, the company link, and the
description — capped at Telegram's 4096-character limit, with a trailing
ellipsis marking any cut.

## Limitations

- **Single-user.** The first chat to send `/start` owns the bot; every
  other chat is ignored.
- **Low-volume scraping.** Each search pulls a small page per poll
  (default: 15 postings). LinkedIn descriptions are not fetched at search
  time; when a posting's description is empty, the LLM judges on
  title + company alone.
- **At-most-once notifications.** A posting is judged first and recorded
  as seen only after a successful judge, so a transient LLM failure never
  silently drops it — the next poll judges it again. If the process dies
  after the record but before Telegram delivery, that one notification is
  lost rather than re-sent. Dedup is global across searches: a job
  notified under one search is never re-notified under an overlapping one.
- **No OCR.** Scanned PDF resumes are unsupported.

## Development

Python ≥ 3.11 and [uv](https://docs.astral.sh/uv/):

```bash
uv sync --frozen                       # runtime + dev dependencies
uv run pytest                          # test suite
uv run ruff check .
uv run mypy src                        # strict mode (mypy.ini)
uv run python -m linkedin_job_checker.main   # run from source (env vars required)
```

## License

Apache-2.0 — see [LICENSE](LICENSE).