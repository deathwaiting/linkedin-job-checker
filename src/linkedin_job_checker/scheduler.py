"""Poll scheduler: a three-stage scrape / judge / notify pipeline.

Stage 1 — **scrape**: :func:`poll_one` scrapes one due search and inserts
every new posting into the store as ``PENDING`` (dedup against this
search *and* every other, so overlapping searches never re-surface a
job). :func:`run` is the long-lived scrape loop: it keeps every enabled
search on its own jittered schedule, backs off exponentially on any
failure (rate limit or otherwise), and paces scrapes within a cycle.

Stage 2 — **judge**: :func:`judge_pending` judges every ``PENDING``
posting of the given searches (a per-posting judge failure stays
``PENDING`` and is retried on the next pass — never batch-fatal);
:func:`judge_loop` runs it as a polling loop, sweeping the store every
``poll_seconds``.

Stage 3 — **notify**: :func:`notify_pending` sends every suitable but
undelivered posting (a failed send leaves it pending for the next
pass); :func:`notify_loop` runs it as a polling loop on the same shape.

All three loops run forever. The judge and notify stages poll on a
fixed interval instead of waiting for a signal from the stage before
them, so a freshly scraped posting reaches the user within at most one
interval of being inserted.

Flood containment is not a per-search "first poll" special case: the
scrape stage drops postings older than the configured age window
(:attr:`Config.max_posting_age_days`) and only suitability-approved
postings are ever sent, so even a brand-new search's first poll reaches
the user with recent matches at most — nothing more.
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
#: Random pause between consecutive scrapes within one cycle (30–60
#: seconds), so a burst of due searches does not hammer the boards
#: back-to-back. No pause follows a cycle's last scrape.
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

    This is the first of three pipeline stages. It scrapes a due search,
    drops postings older than ``max_posting_age_days``, and records every
    remaining result in the store as ``PENDING`` — it neither judges nor
    notifies, which are separate stages driven by :func:`judge_pending`
    and :func:`notify_pending`.

    Postings a later poll re-surfaces are skipped via
    :meth:`Store.is_seen` (local) and :meth:`Store.is_seen_anywhere`
    (cross-search), which preserves the "notify a job once across
    overlapping searches" rule: an already-seen-in-any-search posting is
    marked seen for this search and left out of the judge queue.

    Raises:
        ScrapeRateLimited: the board rate-limited the scrape; propagated
            so the scheduler can back off. Nothing is recorded in that
            case, so a retry starts from scratch.
        Exception: any other scrape/store failure propagates; :func:`run`
            logs it, backs off, and moves on.
    """
    fetched_postings = await scraper(_search(store, search_id).params)

    logger.info(
        "jobspy returned %d postings for search %s", len(fetched_postings), search_id
    )

    cutoff = datetime.date.today() - datetime.timedelta(days=max_posting_age_days)
    postings = [p for p in fetched_postings if _posted_within(p.date_posted, cutoff)]

    logger.debug(
        "filtered out %d old postings", len(fetched_postings) - len(postings)
    )
    inserted = 0
    for posting in postings:
        if store.is_seen(search_id, posting.board, posting.board_job_id):
            # Re-surfaces under this search: already recorded, leave its
            # state (possibly judged/notified) untouched.
            continue
        if store.is_seen_anywhere(posting.board, posting.board_job_id):
            # Judged or notified under another (overlapping) search: skip
            # it here, but record it for this search as a new row, marked
            # JUDGED/UNKNOWN so the judge queue never picks it up and it
            # is never re-notified — later polls skip it locally too.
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
            store.mark_judged(search_id, posting.board, posting.board_job_id, "DUPLICATE")
            continue
        # New posting: mark_seen inserts the row already PENDING (schema
        # default), so it enters the judge queue without further marking.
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
        logger.debug("judging pending postings for search %s", search_id)
        pending = store.pending_jobs(search_id)
        if not pending:
            logger.debug("no pending postings for search %s", search_id)
            continue
        search = next(
            (s for s in store.list_searches() if s.id == search_id), None
        )
        if search is None:
            logger.debug("search %s not found", search_id)
            continue
        logger.debug(
            "judging %d pending postings for search %s", len(pending), search_id
        )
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
    *,
    should_stop: Callable[[], bool] | None = None,
    now_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Run the scrape loop forever (until ``should_stop`` says otherwise).

    This is the first stage of the three-stage pipeline. Every cycle, each
    due search is polled once and then rescheduled with a random jitter in
    ``[poll_min_minutes, poll_max_minutes]``.

    A rate-limited search is *not* hot-retried: its ``next_poll_at`` is
    advanced by an exponentially growing backoff (one poll window,
    doubling per consecutive rate limit, capped at 24h) and the failure
    count resets on the next successful poll. Any other failure while
    polling one search is logged and backed off the same way — a single
    search can neither kill the loop nor get re-scraped every idle cycle.
    Consecutive scrapes within one cycle are paced a random
    ``[_PACE_MIN_SECONDS, _PACE_MAX_SECONDS]`` apart so a burst of due
    searches never hits the boards back-to-back; the pause sits only
    *between* scrapes, never after the last one of a cycle.
    """
    failures: dict[str, int] = {}
    while True:
        now = now_fn()
        due = store.get_next_poll_due(now)
        for index, search_id in enumerate(due):
            try:
                await poll_one(
                    store,
                    scraper,
                    search_id,
                    max_posting_age_days=config.max_posting_age_days,
                )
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
            # Pace the boards: never scrape back-to-back within one cycle
            # — but no pause after the cycle's last scrape either.
            if index < len(due) - 1:
                await sleep_fn(_pace_seconds())
        if should_stop is not None and should_stop():
            return
        await sleep_fn(_IDLE_SLEEP_SECONDS)


async def judge_loop(
    store: Store,
    llm: Judge,
    *,
    poll_seconds: float,
    should_stop: Callable[[], bool] | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Judge pending postings on a fixed-interval polling loop.

    The second stage. Every sweep — immediately on startup, then every
    ``poll_seconds`` — judges every ``PENDING`` posting across all
    searches. The first sweep runs before any sleep, so a restart picks
    up anything left pending without waiting an interval. Judge failures
    are contained per posting inside :func:`judge_pending` (they stay
    ``PENDING`` and are retried next sweep).
    """
    while True:
        search_ids = [s.id for s in store.list_searches()]
        logger.debug("searches to judge: %s", search_ids)
        await judge_pending(store, llm, search_ids)
        if should_stop is not None and should_stop():
            return
        await sleep_fn(poll_seconds)


async def notify_loop(
    store: Store,
    bot: Notifier,
    *,
    poll_seconds: float,
    should_stop: Callable[[], bool] | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Send suitable postings on a fixed-interval polling loop.

    The third stage. Every sweep — immediately on startup, then every
    ``poll_seconds`` — sends every ``SUITABLE``-and-not-yet-notified
    posting across all searches. Send failures are contained per posting
    inside :func:`notify_pending` (they stay awaiting notification and
    are retried next sweep).
    """
    while True:
        search_ids = [s.id for s in store.list_searches()]
        logger.debug("searches to notify: %s", search_ids)
        await notify_pending(store, bot, search_ids)
        if should_stop is not None and should_stop():
            return
        await sleep_fn(poll_seconds)
