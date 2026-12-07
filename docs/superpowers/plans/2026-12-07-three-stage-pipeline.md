# Three-stage pipeline

## Goal

Split the current single `poll_one` (scrape → dedup → judge → notify, all in
one flow) into three concurrent asyncio loops in the one process, coordinated
through the SQLite store plus an `asyncio.Event` for low-latency wakeups:

1. **Scrape loop** (existing 20–45 min jitter): scrapes due searches, inserts
   new postings (`mark_seen`), keeps the first-poll seeding rule, then signals.
2. **Judge loop** (event-driven, sub-second): pulls postings still pending
   judgement, calls the judge, writes the verdict, signals notify.
3. **Notify loop** (event-driven): pulls suitable-but-undelivered postings,
   sends Telegram, marks notified.

Seeding is *preserved*: only genuinely new postings flow to the judge.

## Design decisions (confirmed)

- **One process, three loops** (not separate worker processes).
- **Event-driven** judge + notify (no fixed-interval idle polling).
- **Keep seeding** (no first-poll notification flood).

## State model

Add a `judge_state` column to `jobs` to separate insert from judge from
notify, instead of overloading `suitability` + the old `polled_once` flag:

- `PENDING`  — inserted, not yet judged.
- `JUDGED`   — judged (suitability + reason written), not yet notified.
- `NOTIFIED` — suitable and message sent.
- Not-suitable postings are `JUDGED` and never reach `NOTIFIED`.

Seeding still inserts as `PENDING` but under a search whose `polled_once`
means "already seeded"; the judge loop only judges postings belonging to a
search that has completed its seed poll.

## Store surface changes

- New `jobs.judge_state` column (migration).
- Query methods:
  - `pending_jobs()` — postings due for judging (search seeded + `PENDING`).
  - `pending_notifications()` — `SUITABLE` + not yet notified.
- Transition methods:
  - `mark_judged(...)` — write suitability + reason, set `JUDGED`.
  - `mark_notified(...)` — set `NOTIFIED`.
- Keep `mark_seen` / `is_seen` / cross-search dedup semantics.

## Scheduler restructure

- `scheduler.py`'s `run` becomes the scrape loop only (inserts, no judge/notify).
- New `judge_loop` and `notify_loop` functions.
- `main.py` `_amain` runs `asyncio.gather(bot, scrape_loop, judge_loop, notify_loop)`.

## Verification

- Full suite green (`uv run pytest`), mypy strict, ruff clean.
- Preserve the four seeding tests' intent (judge still runs zero times on a
  seed poll) by encoding "seed completes before the judge loop acts."
