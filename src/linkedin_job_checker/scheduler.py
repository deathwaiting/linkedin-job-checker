"""Poll scheduler: turn due searches into judged, notified job postings.

:func:`poll_one` runs one search end to end — scrape, dedup against the
store (this search *and* every other, so overlapping searches notify a
job once), judge the new postings (a per-posting judge failure is
logged and skipped, never batch-fatal), notify on matches — while
:func:`run` is the long-lived loop that keeps every enabled search on
its own jittered schedule, backing off exponentially on any failure
(rate limit or otherwise) and pacing scrapes so a burst of due
searches never hits the boards back-to-back.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from typing import Protocol

from linkedin_job_checker.config import Config
from linkedin_job_checker.notify import format_notification
from linkedin_job_checker.parameters import SearchParameters
from linkedin_job_checker.scraper import JobPosting, ScrapeRateLimited
from linkedin_job_checker.store import Search, Store, SuitabilityState

#: Seconds to idle between scheduler cycles; the store's own
#: ``next_poll_at`` decides *what* is due, this only decides how often
#: to look.
_IDLE_SLEEP_SECONDS = 30.0
#: Random pause between scrapes within one cycle (1–3 seconds), so a
#: burst of due searches does not hammer the boards back-to-back.
_PACE_MIN_SECONDS = 1.0
_PACE_MAX_SECONDS = 3.0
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


def _search(store: Store, search_id: str) -> Search:
    """The persisted ``Search`` row for ``search_id``."""
    for search in store.list_searches():
        if search.id == search_id:
            return search
    raise ValueError(f"unknown search: {search_id}")


async def poll_one(
    store: Store,
    scraper: Scraper,
    llm: Judge,
    bot: Notifier,
    search_id: str,
    criteria_text: str,
) -> None:
    """Poll one search: scrape, dedup, judge, notify.

    The first poll that actually returns postings only seeds the dedup
    table — ``mark_seen`` for every result, no judging, no notifications
    — so a new search never dumps the whole board on the user. An empty
    or failed scrape does not count as seeded, so a partial first poll
    can never flood later polls.

    Later polls judge each posting never seen before — under this
    search *or any other* (:meth:`Store.is_seen_anywhere`, so
    overlapping searches notify a job once) — and mark it seen only
    *after* a successful judge. A posting whose judge fails (bad LLM
    JSON, a transient outage) is logged and *skipped*: it stays unseen —
    retried on the next poll, never silently dropped — and the rest of
    the batch is still judged and notified on the same poll.

    Raises:
        ScrapeRateLimited: the board rate-limited the scrape; propagated
            so the scheduler can back off. Nothing is seeded in that
            case, so a retry still seeds rather than notify.
        Exception: any other poll failure (a scrape, send, or store
            error) — propagated to the caller; :func:`run` logs it,
            backs off, and moves on. A judge failure never lands here:
            it is contained per posting above.
    """
    postings = await scraper(_search(store, search_id).params)
    logger.info("jobspy returned %d postings for search %s", len(postings), search_id)
    if not store.has_polled(search_id):
        # First poll: seed silently — but only once the board actually
        # answered with postings.
        if not postings:
            return
        for posting in postings:
            store.mark_seen(
                search_id,
                posting.board,
                posting.board_job_id,
                title=posting.title,
                job_url=posting.job_url,
                location=posting.location,
                date_posted=posting.date_posted,
                is_remote=posting.is_remote,
            )
        store.mark_polled(search_id)
        return
    accepted = 0
    rejected = 0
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
                job_url=posting.job_url,
                location=posting.location,
                date_posted=posting.date_posted,
                is_remote=posting.is_remote,
            )
            continue
        try:
            suitable, reason = await llm.judge(_judge_text(posting), criteria_text)
            state: SuitabilityState = "SUITABLE" if suitable else "NOT_SUITABLE"
            # Seen only after a successful judge; the send stays
            # at-most-once (a crash between set_suitability and send
            # loses one message). ``set_suitability`` below persists both
            # the verdict and the judge's reason (``decision_reason``), so
            # the audit API can show the decision and its explanation.
            store.mark_seen(
                search_id,
                posting.board,
                posting.board_job_id,
                title=posting.title,
                job_url=posting.job_url,
                location=posting.location,
                date_posted=posting.date_posted,
                is_remote=posting.is_remote,
            )
            store.set_suitability(search_id, posting.board_job_id, state, reason)
            if suitable:
                accepted += 1
            else:
                rejected += 1
            logger.debug(
                "%s job %s (search %s): %s — %s",
                posting.board,
                posting.board_job_id,
                search_id,
                state,
                reason,
            )
        except Exception as exc:
            # One posting's deterministic judge failure (bad JSON) must
            # not abort the batch: the posting stays unseen and is
            # retried on the next poll, never lost — while the rest of
            # this poll continues below it.
            logger.warning(
                "judge failed for %s job %s (search %s); skipping: %r",
                posting.board,
                posting.board_job_id,
                search_id,
                exc,
            )
            continue
        if suitable:
            await bot.send(format_notification(posting))
    logger.info(
        "search %s: accepted %d, rejected %d", search_id, accepted, rejected
    )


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
    llm: Judge,
    bot: Notifier,
    *,
    should_stop: Callable[[], bool] | None = None,
    now_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Run the scheduler loop forever (until ``should_stop`` says otherwise).

    Every cycle, each due search is polled once and then rescheduled with
    a random jitter in ``[poll_min_minutes, poll_max_minutes]``. A
    rate-limited search is *not* hot-retried: its ``next_poll_at`` is
    advanced by an exponentially growing backoff (one poll window,
    doubling per consecutive rate limit, capped at 24h) and the failure
    count resets on the next successful poll. Any other failure while
    polling one search (a scrape, send, or store error — judge failures
    are contained per posting inside :func:`poll_one`) is logged and
    backed off the same way — a single search can neither kill the loop
    nor get re-scraped every idle cycle. Scrapes within one cycle are
    paced a random 1–3 seconds apart so a burst of due searches never
    hits the boards back-to-back.
    """
    failures: dict[str, int] = {}
    while True:
        now = now_fn()
        searches = {search.id: search for search in store.list_searches()}
        for search_id in store.get_next_poll_due(now):
            search = searches.get(search_id)
            if search is None:
                continue  # cancelled between selection and polling
            try:
                await poll_one(
                    store,
                    scraper,
                    llm,
                    bot,
                    search_id,
                    store.get_criteria_text(search.criteria_id),
                )
            except ScrapeRateLimited:
                failures[search_id] = failures.get(search_id, 0) + 1
                store.touch_search(
                    search_id, now + _backoff_seconds(config, failures[search_id])
                )
            except Exception:
                # Log-and-continue: one search's transient failure (LLM
                # response, Telegram outage, ...) must not stop the
                # others — and rescheduling it with the same failure
                # backoff keeps it from being hot-retried until then.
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
        if should_stop is not None and should_stop():
            return
        await sleep_fn(_IDLE_SLEEP_SECONDS)
