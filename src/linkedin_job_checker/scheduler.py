"""Poll scheduler: a three-stage scrape / judge / notify pipeline.

Stage 1 — **scrape**: :func:`poll_one` scrapes one due search and inserts
every new posting into the store as ``PENDING`` (dedup against this
search *and* every other, so overlapping searches never re-surface a
job). :func:`run` is the long-lived scrape loop: it keeps every enabled
search on its own jittered schedule, backs off exponentially on any
failure (rate limit or otherwise), paces scrapes within a cycle, and
signals :data:`judge_wake` whenever a poll inserted something.

Stage 2 — **judge**: :func:`judge_pending` judges every ``PENDING``
posting of the given searches (a per-posting judge failure stays
``PENDING`` and is retried on the next pass — never batch-fatal);
:func:`judge_loop` runs it event-driven off :data:`judge_wake` and then
signals :data:`notify_wake`.

Stage 3 — **notify**: :func:`notify_pending` sends every suitable but
undelivered posting (a failed send leaves it pending for the next
pass); :func:`notify_loop` runs it event-driven off :data:`notify_wake`.

Seeding is preserved throughout: the first non-empty poll of a search
only marks the board seen (no judge, no notifications), so a new
search never floods the user.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import random
import time
from collections.abc import Awaitable, Callable
from typing import Protocol

from linkedin_job_checker.config import DEFAULT_MAX_POSTING_AGE_DAYS, Config
from linkedin_job_checker.notify import format_notification
from linkedin_job_checker.parameters import SearchParameters
from linkedin_job_checker.scraper import JobPosting, ScrapeRateLimited
from linkedin_job_checker.store import JobRecord, Search, Store, SuitabilityState

#: Seconds to idle between scheduler cycles; the store's own
#: ``next_poll_at`` decides *what* is due, this only decides how often
#: to look.
_IDLE_SLEEP_SECONDS = 30.0
#: Random pause between scrapes within one cycle (1–3 seconds), so a
#: burst of due searches does not hammer the boards back-to-back.
_PACE_MIN_SECONDS = 30.0
_PACE_MAX_SECONDS = 60.0
#: Ceiling for the exponential rate-limit backoff (24 hours).
_BACKOFF_CAP_SECONDS = 24 * 60 * 60.0

logger = logging.getLogger(__name__)

#: One scrape call: search parameters in, postings out.
Scraper = Callable[[SearchParameters], Awaitable[list[JobPosting]]]


class Judge(Protocol):
    """The ``judge`` slice of ``LLMClient`` the scheduler depends on.

    Kept as a narrow protocol (mirroring ``Store``) so tests plug in a
    stub while the real ``LLMClient`` satisfies it structurally.
    """

    async def judge(self, description: str, criteria: str) -> tuple[bool, str]: ...


class Notifier(Protocol):
    """The messaging slice the scheduler depends on: send one text."""

    async def send(self, text: str) -> None: ...


def _judge_text(posting: JobPosting) -> str:
    """The text handed to the judge for one posting.

    v1 limitation: ``scrape`` runs with ``linkedin_fetch_description=False``
    and this task deliberately does not bolt on a second JobSpy
    description fetch, so descriptions are often empty. The judge then
    sees title and company only — accepted for v1; the criteria filter
    still keeps noise down.
    """
    if posting.description.strip():
        return posting.description
    return f"{posting.title} at {posting.company}"


def _judge_text_for(job: JobRecord) -> str:
    """The judge input reconstructed from a persisted ``JobRecord``.

    The judge stage consumes the ``jobs`` row (title/company/description),
    so it rebuilds the exact text ``_judge_text`` produced at scrape time.
    """
    if job.description.strip():
        return job.description
    return f"{job.title} at {job.company}"


def _search(store: Store, search_id: str) -> Search:
    """The persisted ``Search`` row for ``search_id``."""
    for search in store.list_searches():
        if search.id == search_id:
            return search
    raise ValueError(f"unknown search: {search_id}")


def _posted_within(date_text: str, cutoff: datetime.date) -> bool:
    """Whether a posting's ISO ``date_posted`` falls within the age window.

    Empty or unparseable dates are **kept**: losing a real job to a
    formatting quirk is worse than letting an old one through, and some
    boards simply do not report exact dates (JobSpy's ``hours_old`` still
    scopes those server-side).
    """
    try:
        posted = datetime.date.fromisoformat(date_text)
    except ValueError:
        return True
    return posted >= cutoff


async def poll_one(
    store: Store,
    scraper: Scraper,
    search_id: str,
    *,
    max_posting_age_days: int = DEFAULT_MAX_POSTING_AGE_DAYS,
) -> int:
    """Poll one search: scrape and insert new postings (the scrape stage).

    This is the first of three pipeline stages. It scrapes a due search
    and records every result in the store as ``PENDING`` — it neither
    judges nor notifies, which are now separate stages driven by
    :func:`judge_pending` and :func:`notify_pending`.

    The first poll that actually returns postings still only seeds the
    dedup table (``mark_seen`` for every result, ``mark_polled``) so a
    new search never dumps the whole board on the user. An empty or
    failed scrape does not count as seeded, so a partial first poll can
    never flood later polls. Seeded postings are marked seen for the
    search but never judged: the judge stage only consumes postings of
    searches that have completed their seed poll
    (:meth:`Store.has_polled`).

    Postings a later poll re-surfaces are skipped via
    :meth:`Store.is_seen` (local) and :meth:`Store.is_seen_anywhere`
    (cross-search), which preserves the "notify a job once across
    overlapping searches" rule: an already-seen-in-any-search posting is
    marked seen for this search and left out of the judge queue.

    Raises:
        ScrapeRateLimited: the board rate-limited the scrape; propagated
            so the scheduler can back off. Nothing is seeded in that
            case, so a retry still seeds rather than judge.
        Exception: any other scrape/store failure propagates; :func:`run`
            logs it, backs off, and moves on.
    """
    fetched_postings = await scraper(_search(store, search_id).params)

    logger.info(
        "jobspy returned %d postings for search %s", len(fetched_postings), search_id
    )

    cutoff = datetime.date.today() - datetime.timedelta(days=max_posting_age_days)
    postings = [p for p in fetched_postings if _posted_within(p.date_posted, cutoff)]

    logger.info(
        "filtered out %d old postings", len(fetched_postings) - len(postings)
    )
    if not store.has_polled(search_id):
        # First poll: seed silently — but only once the board actually
        # answered with postings.
        if not postings:
            return 0
        logger.info(
            "seeding search %s: %d existing postings marked seen "
            "(no judge, no notifications — this is the first poll)",
            search_id,
            len(postings),
        )
        for posting in postings:
            store.mark_seen(
                search_id,
                posting.board,
                posting.board_job_id,
                title=posting.title,
                company=posting.company,
                company_url=posting.company_url,
                job_url=posting.job_url,
                description=posting.description,
                location=posting.location,
                date_posted=posting.date_posted,
                is_remote=posting.is_remote,
            )
            # Seeded postings are recorded as already-judged with no
            # verdict (suitability UNKNOWN), so they are never judged or
            # notified — the whole point of the first-poll seed.
            store.mark_judged(search_id, posting.board, posting.board_job_id, "UNKNOWN")
        store.mark_polled(search_id)
        return 0
    inserted = 0
    for posting in postings:
        if store.is_seen(search_id, posting.board, posting.board_job_id):
            continue
        if store.is_seen_anywhere(posting.board, posting.board_job_id):
            # Judged or notified under another (overlapping) search: skip
            # it here, but still mark it seen for this search so later
            # polls skip it without re-checking every other search.
            store.mark_seen(
                search_id,
                posting.board,
                posting.board_job_id,
                title=posting.title,
                company=posting.company,
                company_url=posting.company_url,
                job_url=posting.job_url,
                description=posting.description,
                location=posting.location,
                date_posted=posting.date_posted,
                is_remote=posting.is_remote,
            )
            # Already judged or notified under another (overlapping)
            # search: record it for this search as already-handled so the
            # judge loop never re-judges it here.
            store.mark_judged(search_id, posting.board, posting.board_job_id, "UNKNOWN")
            continue
        # New posting: insert as PENDING for the judge stage.
        store.mark_seen(
            search_id,
            posting.board,
            posting.board_job_id,
            title=posting.title,
            company=posting.company,
            company_url=posting.company_url,
            job_url=posting.job_url,
            description=posting.description,
            location=posting.location,
            date_posted=posting.date_posted,
            is_remote=posting.is_remote,
        )
        inserted += 1
    if inserted:
        logger.info("search %s: inserted %d new postings", search_id, inserted)
    return inserted


async def judge_pending(
    store: Store,
    llm: Judge,
    search_ids: list[str],
) -> None:
    """Judge every ``PENDING`` posting of ``search_ids`` (the judge stage).

    For each search, pull its ``PENDING`` postings and judge them one by
    one. A successful judge writes the verdict and moves the posting to
    ``JUDGED`` (``SUITABLE`` postings then await the notify stage). A
    judge that fails is logged and left ``PENDING`` so the next pass
    retries it — it is never silently dropped, and one failure does not
    abort the batch.
    """
    for search_id in search_ids:
        pending = store.pending_jobs(search_id)
        if not pending:
            continue
        search = next(
            (s for s in store.list_searches() if s.id == search_id), None
        )
        if search is None:
            continue
        criteria = store.get_criteria_text(search.criteria_id)
        for job in pending:
            try:
                suitable, reason = await llm.judge(
                    _judge_text_for(job), criteria
                )
                state: SuitabilityState = "SUITABLE" if suitable else "NOT_SUITABLE"
                store.mark_judged(search_id, job.board, job.board_job_id, state, reason)
                logger.debug(
                    "%s job %s (search %s): %s — %s",
                    job.board,
                    job.board_job_id,
                    search_id,
                    state,
                    reason,
                )
            except Exception as exc:  # noqa: BLE001 — see note below
                # One posting's judge failure (bad JSON, a transient
                # outage) must not abort the batch: it stays PENDING and
                # is retried on the next pass, never lost.
                logger.warning(
                    "judge failed for %s job %s (search %s); will retry: %r",
                    job.board,
                    job.board_job_id,
                    search_id,
                    exc,
                )


async def notify_pending(
    store: Store,
    bot: Notifier,
    search_ids: list[str],
) -> None:
    """Send every ``SUITABLE``-and-not-yet-notified posting (notify stage).

    Pulls each search's postings that are ``SUITABLE`` and ``JUDGED``,
    sends one Telegram message each, and marks them ``NOTIFIED`` only
    after a successful send — so a failed send (Telegram outage) leaves
    the posting awaiting notification for the next pass, while a crash
    after the mark but before returning loses at most one message
    (at-most-once, as documented).
    """
    for search_id in search_ids:
        for job in store.pending_notifications(search_id):
            postings = _records_to_postings([job])
            text = format_notification(postings[0])
            try:
                await bot.send(text)
            except Exception:  # noqa: BLE001 — a Telegram outage must not kill the loop
                logger.exception(
                    "failed to notify %s job %s (search %s); will retry",
                    job.board,
                    job.board_job_id,
                    search_id,
                )
                continue
            store.mark_notified(search_id, job.board, job.board_job_id)


def _records_to_postings(jobs: list[JobRecord]) -> list[JobPosting]:
    """Reconstruct the minimal ``JobPosting`` shape for formatting."""
    return [
        JobPosting(
            board=job.board,
            board_job_id=job.board_job_id,
            title=job.title,
            company=job.company,
            job_url=job.job_url,
            company_url=job.company_url,
            description=job.description,
            location=job.location,
            date_posted=job.date_posted,
            is_remote=job.is_remote,
        )
        for job in jobs
    ]


def _jitter_seconds(config: Config) -> float:
    """Uniform poll jitter in ``[poll_min_minutes, poll_max_minutes]``."""
    return random.uniform(config.poll_min_minutes * 60, config.poll_max_minutes * 60)


def _backoff_seconds(config: Config, failures: int) -> float:
    """Exponential rate-limit backoff: one poll window, doubling per failure."""
    delay: float = config.poll_min_minutes * 60 * (2 ** (failures - 1))
    return min(delay, _BACKOFF_CAP_SECONDS)


def _pace_seconds() -> float:
    """A random inter-scrape pause inside ``[_PACE_MIN, _PACE_MAX]``."""
    return random.uniform(_PACE_MIN_SECONDS, _PACE_MAX_SECONDS)


async def run(
    config: Config,
    store: Store,
    scraper: Scraper,
    judge_wake: asyncio.Event,
    *,
    should_stop: Callable[[], bool] | None = None,
    now_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Run the scrape loop forever (until ``should_stop`` says otherwise).

    This is the first stage of the three-stage pipeline. Every cycle, each
    due search is polled once and then rescheduled with a random jitter in
    ``[poll_min_minutes, poll_max_minutes]``. When a poll inserts new
    postings, ``judge_wake`` is set so the judge stage runs promptly.

    A rate-limited search is *not* hot-retried: its ``next_poll_at`` is
    advanced by an exponentially growing backoff (one poll window,
    doubling per consecutive rate limit, capped at 24h) and the failure
    count resets on the next successful poll. Any other failure while
    polling one search is logged and backed off the same way — a single
    search can neither kill the loop nor get re-scraped every idle cycle.
    Scrapes within one cycle are paced a random 1–3 seconds apart so a
    burst of due searches never hits the boards back-to-back.
    """
    failures: dict[str, int] = {}
    while True:
        now = now_fn()
        inserted_any = False
        for search_id in store.get_next_poll_due(now):
            try:
                inserted = await poll_one(
                    store,
                    scraper,
                    search_id,
                    max_posting_age_days=config.max_posting_age_days,
                )
                inserted_any = inserted_any or inserted > 0
            except ScrapeRateLimited:
                failures[search_id] = failures.get(search_id, 0) + 1
                store.touch_search(
                    search_id, now + _backoff_seconds(config, failures[search_id])
                )
            except Exception:
                # Log-and-continue: one search's transient failure must
                # not stop the others — and rescheduling it with the same
                # failure backoff keeps it from being hot-retried until
                # then.
                failures[search_id] = failures.get(search_id, 0) + 1
                logger.exception("poll of search %s failed; continuing", search_id)
                store.touch_search(
                    search_id, now + _backoff_seconds(config, failures[search_id])
                )
            else:
                failures.pop(search_id, None)
                store.touch_search(search_id, now + _jitter_seconds(config))
            # Pace the boards: never scrape back-to-back within one cycle.
            await sleep_fn(_pace_seconds())
        if inserted_any:
            judge_wake.set()
        if should_stop is not None and should_stop():
            return
        await sleep_fn(_IDLE_SLEEP_SECONDS)


async def judge_loop(
    store: Store,
    llm: Judge,
    notify_wake: asyncio.Event,
    *,
    judge_wake: asyncio.Event,
    should_stop: Callable[[], bool] | None = None,
) -> None:
    """Judge pending postings whenever the scrape loop signals ``judge_wake``.

    The second stage. It blocks on ``judge_wake``; once set it judges every
    ``PENDING`` posting across all searches, then sets ``notify_wake`` so
    the notify stage runs when there is anything suitable to send. Judge
    failures are contained per posting inside :func:`judge_pending` (they
    stay ``PENDING`` and are retried next pass).
    """
    while True:
        await judge_wake.wait()
        judge_wake.clear()
        search_ids = [s.id for s in store.list_searches()]
        await judge_pending(store, llm, search_ids)
        notify_wake.set()
        if should_stop is not None and should_stop():
            return


async def notify_loop(
    store: Store,
    bot: Notifier,
    *,
    notify_wake: asyncio.Event,
    should_stop: Callable[[], bool] | None = None,
) -> None:
    """Send suitable postings whenever the judge loop signals ``notify_wake``.

    The third stage. It blocks on ``notify_wake``; once set it sends every
    ``SUITABLE``-and-not-yet-notified posting across all searches, then
    clears the event. Send failures are contained per posting inside
    :func:`notify_pending` (they stay awaiting notification and are
    retried next pass).
    """
    while True:
        await notify_wake.wait()
        notify_wake.clear()
        search_ids = [s.id for s in store.list_searches()]
        await notify_pending(store, bot, search_ids)
        if should_stop is not None and should_stop():
            return
