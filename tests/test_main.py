"""Tests for the main wiring: TelegramNotifier send tolerance."""

from __future__ import annotations

import asyncio

from linkedin_job_checker.main import TelegramNotifier
from linkedin_job_checker.sqlite_store import SqliteStore


class StubBot:
    """aiogram ``Bot`` stand-in: records sends, or raises a canned error."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat_id: int, text: str) -> None:
        if self.error is not None:
            raise self.error
        self.sent.append((chat_id, text))


def test_send_delivers_to_the_registered_chat():
    store = SqliteStore(":memory:")
    store.register_user(42)
    bot = StubBot()
    asyncio.run(TelegramNotifier(bot, store).send("hello"))
    assert bot.sent == [(42, "hello")]


def test_send_without_registered_user_is_dropped():
    store = SqliteStore(":memory:")
    bot = StubBot()
    asyncio.run(TelegramNotifier(bot, store).send("hello"))
    assert bot.sent == []


def test_send_swallows_delivery_errors(caplog):
    store = SqliteStore(":memory:")
    store.register_user(42)
    bot = StubBot(error=RuntimeError("telegram is down"))
    with caplog.at_level("ERROR"):
        asyncio.run(TelegramNotifier(bot, store).send("hello"))
    assert "telegram is down" in caplog.text
