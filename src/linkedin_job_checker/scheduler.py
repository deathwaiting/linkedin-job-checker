"""Poll scheduler: turn due searches into judged, notified job postings.

:func:`poll_one` runs one search end to end — scrape, dedup against the
store, judge the new postings, notify on matches — while :func:`run` is
the long-lived loop that keeps every enabled search on its own jittered
schedule, backing off exponentially when a board rate-limits us.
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

    The first-ever poll only seeds the dedup table — ``mark_seen`` for
    every result, no judging, no notifications — so a new search never
    dumps the whole board on the user. Later polls judge and notify only
    postings never seen before, marking each one seen *before* judging
    so a crash mid-judge can never re-notify it.

    Raises:
        ScrapeRateLimited: the board rate-limited the scrape; propagated
            so the scheduler can back off. Nothing is seeded in that
            case, so a retry still seeds rather than notify.
        Exception: any other poll failure (LLM response, send error) —
            propagated to the caller; :func:`run` logs it and moves on.
    """
    postings = await scraper(_search(store, search_id).params)
    if not store.has_polled(search_id):
        # First-ever poll: seed silently.
        for posting in postings:
            store.mark_seen(search_id, posting.board, posting.board_job_id)
        store.mark_polled(search_id)
        return
    for posting in postings:
        if store.is_seen(search_id, posting.board, posting.board_job_id):
            continue
        store.mark_seen(search_id, posting.board, posting.board_job_id)
        suitable, _reason = await llm.judge(_judge_text(posting), criteria_text)
        state: SuitabilityState = "SUITABLE" if suitable else "NOT_SUITABLE"
        store.set_suitability(search_id, posting.board_job_id, state)
        if suitable:
            await bot.send(format_notification(posting))


def _jitter_seconds(config: Config) -> float:
    """Uniform poll jitter in ``[poll_min_minutes, poll_max_minutes]``."""
    return random.uniform(config.poll_min_minutes * 60, config.poll_max_minutes * 60)


def _backoff_seconds(config: Config, failures: int) -> float:
    """Exponential rate-limit backoff: one poll window, doubling per failure."""
    delay: float = config.poll_min_minutes * 60 * (2 ** (failures - 1))
    return min(delay, _BACKOFF_CAP_SECONDS)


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
    polling one search (LLM error, Telegram send error, ...) is logged
    and skipped — a single search can never kill the loop.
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
                continue
            except Exception:
                # Log-and-continue: one search's transient failure (LLM
                # response, Telegram outage, ...) must not stop the others.
                logger.exception("poll of search %s failed; continuing", search_id)
                continue
            failures.pop(search_id, None)
            store.touch_search(search_id, now + _jitter_seconds(config))
        if should_stop is not None and should_stop():
            return
        await sleep_fn(_IDLE_SLEEP_SECONDS)
