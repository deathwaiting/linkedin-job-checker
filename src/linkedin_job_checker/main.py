"""Process entry: wire config, store, LLM, bot, and scheduler together.

Running this module starts four concurrent asyncio tasks: the aiogram
dispatcher (Telegram command surface), the scrape loop
(:func:`linkedin_job_checker.scheduler.run`), and the event-driven judge
and notify loops (:func:`~linkedin_job_checker.scheduler.judge_loop`,
:func:`~linkedin_job_checker.scheduler.notify_loop`) that make up the
three-stage pipeline.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections.abc import Callable
from http.server import ThreadingHTTPServer

from aiogram import Bot

from linkedin_job_checker.api import build_api
from linkedin_job_checker.bot import build_bot
from linkedin_job_checker.config import Config, load_config
from linkedin_job_checker.llm import LLMClient
from linkedin_job_checker.scheduler import judge_loop, notify_loop, run
from linkedin_job_checker.scraper import scrape
from linkedin_job_checker.sqlite_store import SqliteStore
from linkedin_job_checker.store import Store

logger = logging.getLogger(__name__)


def configure_logging() -> None:
    """Attach a stdout handler so logs reach ``docker logs``.

    The application logs via the stdlib ``logging`` module but never
    configured it, so Python's "last resort" handler (WARNING+ to stderr)
    silently dropped every ``info``/``debug`` record — leaving the
    container with no visible output. Configuring the root logger once at
    startup routes all levels to stdout, which Docker captures.

    The level comes from the ``LOG_LEVEL`` environment variable (a stdlib
    level name such as ``DEBUG``/``INFO``/``WARNING``/``ERROR``, matched
    case-insensitively), defaulting to ``INFO``. An unrecognised value
    silently falls back to ``INFO`` rather than crashing startup.
    """
    level_name = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    if not isinstance(level, int):
        level = logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


class TelegramNotifier:
    """Adapter turning scheduler ``send`` calls into aiogram messages.

    The destination chat id is resolved per send so a user registering
    mid-run is picked up without rewiring. With no registered user yet
    there is nobody to deliver to, so the notification is dropped.
    """

    def __init__(self, bot: Bot, store: Store) -> None:
        self._bot = bot
        self._store = store

    async def send(self, text: str) -> None:
        """Deliver ``text`` to the registered chat, if any.

        A delivery failure is logged and swallowed: a Telegram outage
        must never take the scheduler down — the posting stays recorded
        as seen, so a lost message is preferable to a dead loop.
        """
        chat_id = self._store.get_active_chat_id()
        if chat_id is None:
            return
        try:
            await self._bot.send_message(chat_id, text)
        except Exception:
            logger.exception("failed to deliver notification to chat %s", chat_id)


def start_audit_api(
    store: Store,
    config: Config,
    *,
    build_api_fn: Callable[[Store, str, int], ThreadingHTTPServer | None] = build_api,
) -> ThreadingHTTPServer | None:
    """Start the audit API in a daemon thread, or ``None`` when disabled.

    When ``config.api_password`` is empty the surface is off and nothing is
    started. Otherwise the server (from ``build_api_fn``) is run with
    ``serve_forever`` in its own thread and returned so the caller can shut
    it down on exit.
    """
    server = build_api_fn(store, config.api_password, config.api_port)
    if server is None:
        return None
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def restagger_due(store: Store, now: float) -> None:
    """Re-jitter enabled, past-due searches so startup does not burst."""
    store.restagger_due(now)


async def _amain(config: Config, store: SqliteStore) -> None:
    """Run the Telegram dispatcher and the three pipeline stages concurrently."""
    restagger_due(store, time.time())
    api_server = start_audit_api(store, config)
    llm = LLMClient(config)
    bot, dispatcher = build_bot(config, store, llm)
    notifier = TelegramNotifier(bot, store)
    # The three-stage pipeline is coordinated by two events: the scrape
    # loop signals ``judge_wake`` when it inserts new postings, and the
    # judge loop signals ``notify_wake`` when it finishes judging.
    judge_wake = asyncio.Event()
    notify_wake = asyncio.Event()
    try:
        await asyncio.gather(
            dispatcher.start_polling(bot),
            run(config, store, scrape, judge_wake),
            judge_loop(store, llm, notify_wake, judge_wake=judge_wake),
            notify_loop(store, notifier, notify_wake=notify_wake),
        )
    finally:
        if api_server is not None:
            api_server.shutdown()
        await bot.session.close()


def main() -> None:
    """Load config and state, then serve until interrupted."""
    configure_logging()
    config = load_config()
    store = SqliteStore(config.db_path)
    asyncio.run(_amain(config, store))


if __name__ == "__main__":
    main()
