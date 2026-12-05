"""Process entry: wire config, store, LLM, bot, and scheduler together.

Running this module starts two long-lived asyncio tasks: the aiogram
dispatcher (Telegram command surface) and the poll scheduler
(:func:`linkedin_job_checker.scheduler.run`).
"""

from __future__ import annotations

import asyncio
import logging

from aiogram import Bot

from linkedin_job_checker.bot import build_bot
from linkedin_job_checker.config import Config, load_config
from linkedin_job_checker.llm import LLMClient
from linkedin_job_checker.scheduler import run
from linkedin_job_checker.scraper import scrape
from linkedin_job_checker.sqlite_store import SqliteStore
from linkedin_job_checker.store import Store

logger = logging.getLogger(__name__)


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


async def _amain(config: Config, store: SqliteStore) -> None:
    """Run the Telegram dispatcher and the poll loop concurrently."""
    llm = LLMClient(config)
    bot, dispatcher = build_bot(config, store, llm)
    notifier = TelegramNotifier(bot, store)
    try:
        await asyncio.gather(
            dispatcher.start_polling(bot),
            run(config, store, scrape, llm, notifier),
        )
    finally:
        await bot.session.close()


def main() -> None:
    """Load config and state, then serve until interrupted."""
    config = load_config()
    store = SqliteStore(config.db_path)
    asyncio.run(_amain(config, store))


if __name__ == "__main__":
    main()
