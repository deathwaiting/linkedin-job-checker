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


class _StubServer:
    """Stand-in HTTPServer: records serve_forever, no real socket."""

    def __init__(self):
        self.serve_called = False
        self.shutdown_called = False

    def serve_forever(self):
        self.serve_called = True

    def shutdown(self):
        self.shutdown_called = True


class _StubStore:
    """Minimal Store stand-in tracking restagger_due calls."""

    def __init__(self):
        self.restagger_calls: list[float] = []

    def restagger_due(self, now: float) -> None:
        self.restagger_calls.append(now)


def _config(api_password="", api_port=8080, api_username="admin"):
    from linkedin_job_checker.config import Config

    return Config(
        telegram_bot_token="t",
        openrouter_api_key="k",
        api_password=api_password,
        api_username=api_username,
        api_port=api_port,
    )


def test_start_audit_api_disabled_when_build_returns_none():
    from linkedin_job_checker.main import start_audit_api

    calls: list = []

    def fake_build(store, username, password, port):
        calls.append((username, password, port))
        return None

    server = start_audit_api(
        _StubStore(), _config(api_password=""), build_api_fn=fake_build
    )
    assert server is None
    # The empty-password decision is delegated to build_api (the real one
    # returns None for an empty password); no server is started either way.
    # The tuple pins the argument order: username, then password, then port.
    assert calls == [("admin", "", 8080)]


def test_start_audit_api_runs_server_when_password_set():
    from linkedin_job_checker.main import start_audit_api

    fake = _StubServer()

    def fake_build(store, username, password, port):
        assert username == "boss"
        assert password == "s3cret"
        assert port == 9090
        return fake

    server = start_audit_api(
        _StubStore(),
        _config(api_password="s3cret", api_port=9090, api_username="boss"),
        build_api_fn=fake_build,
    )
    assert server is fake
    assert fake.serve_called is True
    server.shutdown()
    assert fake.shutdown_called is True


def test_restagger_due_propagates_now():
    from linkedin_job_checker.main import restagger_due

    store = _StubStore()
    restagger_due(store, 123.0)
    assert store.restagger_calls == [123.0]
