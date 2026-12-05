"""Tests for the Telegram bot: command bodies, auth guard, and dispatcher wiring."""

import asyncio
import io
import json
import sqlite3
import time
import urllib.error
from pathlib import Path
from typing import Any

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import GetFile, SendMessage, TelegramMethod
from aiogram.types import Document, File, Update
from docx import Document as DocxDocument

from linkedin_job_checker.bot import (
    EMPTY_SEARCHES_TEXT,
    build_dispatcher,
    cancel_job_search_command,
    download_resume,
    list_job_searches_command,
    set_criteria_command,
    set_job_search_keywords_command,
    start_command,
)
from linkedin_job_checker.llm import LLMResponseError
from linkedin_job_checker.models import TranslatedStructure
from linkedin_job_checker.parameters import SearchParameters
from linkedin_job_checker.sqlite_store import SqliteStore


class StubLLM:
    """LLM stand-in: returns one canned structure per ``translate`` call."""

    def __init__(self, *structures: TranslatedStructure) -> None:
        self.calls: list[tuple[str, str | None]] = []
        self._structures = list(structures)

    async def translate(self, criteria: str, resume: str | None) -> TranslatedStructure:
        """Record the call and hand back the next canned structure."""
        self.calls.append((criteria, resume))
        if not self._structures:
            raise AssertionError("unexpected extra LLM call")
        return self._structures.pop(0)


OWNER = 100
FOREIGN = 200
TOKEN = "123456:TEST-TOKEN"


@pytest.fixture(autouse=True)
def _config_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide the env vars ``load_config`` needs inside the service."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("JOB_SITES", "linkedin,indeed,bayt")


class MockedSession(BaseSession):
    """Session that records every outgoing request and never touches the network.

    Serves canned downloads from :attr:`files` (``file_id -> bytes``) so the
    document flow runs through the real ``Bot.get_file``/``Bot.download`` code.
    """

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[TelegramMethod[Any]] = []
        self.files: dict[str, bytes] = {}
        self._served: dict[str, bytes] = {}

    async def close(self) -> None:
        return

    async def make_request(
        self, bot: Bot, method: TelegramMethod[Any], timeout: int | None = None
    ) -> Any:
        self.requests.append(method)
        if isinstance(method, GetFile):
            content = self.files[method.file_id]
            path = method.file_id  # fake path; the download URL ends with it
            self._served[path] = content
            return File(
                file_id=method.file_id,
                file_unique_id=method.file_id,
                file_size=len(content),
                file_path=path,
            )
        return method.__returning__.model_construct()

    async def stream_content(
        self,
        url: str,
        headers: dict[str, Any] | None = None,
        timeout: int = 30,
        chunk_size: int = 65536,
        raise_for_status: bool = True,
    ) -> Any:
        content = self._served[url.rsplit("/", 1)[-1]]
        yield content


class FailingDownloadSession(MockedSession):
    """Session whose GetFile (the resume download) always fails."""

    async def make_request(
        self, bot: Bot, method: TelegramMethod[Any], timeout: int | None = None
    ) -> Any:
        if isinstance(method, GetFile):
            raise OSError("telegram file download failed")
        return await super().make_request(bot, method, timeout=timeout)


def make_update(
    bot: Bot,
    chat_id: int,
    text: str | None = None,
    caption: str | None = None,
    document: dict[str, Any] | None = None,
) -> Update:
    """Build a message ``Update`` bound to ``bot`` (aiogram test pattern)."""
    message: dict[str, Any] = {
        "message_id": 1,
        "date": int(time.time()),
        "chat": {"id": chat_id, "type": "private"},
        "from": {"id": chat_id, "is_bot": False, "first_name": "T"},
    }
    if text is not None:
        message["text"] = text
    if caption is not None:
        message["caption"] = caption
    if document is not None:
        message["document"] = document
    return Update.model_validate(
        {"update_id": 1, "message": message}, context={"bot": bot}
    )


def _docx_bytes(paragraphs: list[str]) -> bytes:
    """Serialize a minimal in-memory .docx so resume extraction runs for real."""
    document = DocxDocument()
    for paragraph in paragraphs:
        document.add_paragraph(paragraph)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _one_search_store(db_path: str = ":memory:") -> SqliteStore:
    """A store owned by OWNER with exactly one enabled search."""
    store = SqliteStore(db_path)
    asyncio.run(start_command(store, OWNER))
    store.add_search(
        store.upsert_criteria("go roles"),
        SearchParameters(
            site_name=["linkedin", "indeed"],
            search_term="go engineer",
            location="Egypt",
        ),
    )
    return store


def _fetch_keywords(db_path: str, search_id: str) -> object:
    """Read one search's ``keywords_json`` straight from the database file."""
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT keywords_json FROM searches WHERE id = ?", (search_id,)
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    return json.loads(row[0])


# --- /start -----------------------------------------------------------------


def test_start_first_registration_greets() -> None:
    store = SqliteStore(":memory:")
    reply = asyncio.run(start_command(store, OWNER))
    assert reply is not None
    assert store.get_active_chat_id() == OWNER


def test_start_reregistration_short_reply() -> None:
    store = SqliteStore(":memory:")
    first = asyncio.run(start_command(store, OWNER))
    second = asyncio.run(start_command(store, OWNER))
    assert first is not None and second is not None
    assert second != first  # a short "already registered" style reply
    assert store.get_active_chat_id() == OWNER


def test_start_from_foreign_chat_is_ignored() -> None:
    store = _one_search_store()
    reply = asyncio.run(start_command(store, FOREIGN))
    assert reply is None
    assert store.get_active_chat_id() == OWNER


# --- /set-criteria ----------------------------------------------------------


def test_set_criteria_creates_searches() -> None:
    store = _one_search_store()
    llm = StubLLM(TranslatedStructure(regions=["Egypt"], stacks=["go", "python"]))
    reply = asyncio.run(set_criteria_command(store, llm, OWNER, "go roles", None))
    assert reply is not None
    assert "2" in reply  # one search per stack
    assert len(store.list_searches()) == 3  # the pre-existing one plus two


def test_set_criteria_passes_resume_text_to_llm() -> None:
    store = _one_search_store()
    llm = StubLLM(TranslatedStructure(regions=["Egypt"]))
    data = _docx_bytes(["Golang engineer", "works with grpc"])
    reply = asyncio.run(
        set_criteria_command(store, llm, OWNER, "go roles", ("resume.docx", data))
    )
    assert reply is not None
    assert llm.calls[0] == ("go roles", "Golang engineer\nworks with grpc")


def test_set_criteria_usage_hint_without_text_or_document() -> None:
    store = _one_search_store()
    reply = asyncio.run(set_criteria_command(store, StubLLM(), OWNER, "  ", None))
    assert reply is not None
    assert "usage" in reply.lower() or "send" in reply.lower()
    assert len(store.list_searches()) == 1  # nothing was created


def test_set_criteria_llm_failure_gets_friendly_reply() -> None:
    # Regression (no friendly Telegram error for LLM failures): the
    # translator retries once itself; a persistently bad response must
    # surface as a short friendly reply — not silence — and create no
    # searches.
    store = _one_search_store()

    class ExplodingLLM:
        async def translate(
            self, criteria: str, resume: str | None
        ) -> TranslatedStructure:
            raise LLMResponseError("translate: no valid TranslatedStructure")

    reply = asyncio.run(
        set_criteria_command(store, ExplodingLLM(), OWNER, "go roles", None)
    )
    assert reply is not None
    assert "rephrase" in reply.lower()
    assert len(store.list_searches()) == 1  # nothing was created


def test_set_criteria_network_failure_gets_friendly_reply() -> None:
    # An OpenRouter/network outage raises URLError (an OSError) out of
    # the translator: same short friendly reply, nothing created.
    store = _one_search_store()

    class DownLLM:
        async def translate(
            self, criteria: str, resume: str | None
        ) -> TranslatedStructure:
            raise urllib.error.URLError("openrouter unreachable")

    reply = asyncio.run(
        set_criteria_command(store, DownLLM(), OWNER, "go roles", None)
    )
    assert reply is not None
    assert "rephrase" in reply.lower()
    assert len(store.list_searches()) == 1


def test_set_criteria_from_foreign_chat_is_ignored() -> None:
    store = _one_search_store()
    llm = StubLLM(TranslatedStructure(regions=["Egypt"]))
    before = store.list_searches()
    reply = asyncio.run(set_criteria_command(store, llm, FOREIGN, "go roles", None))
    assert reply is None
    assert llm.calls == []
    assert store.list_searches() == before


# --- /list-job-search -------------------------------------------------------


def test_list_job_searches_lists_ids_and_params() -> None:
    store = _one_search_store()
    reply = list_job_searches_command(store, OWNER)
    assert reply != []
    text = "\n".join(reply)
    search = store.list_searches()[0]
    assert search.id in text
    assert "go engineer" in text
    assert "Egypt" in text
    assert "linkedin" in text


def test_list_job_searches_marks_cancelled_and_empty_states() -> None:
    empty = SqliteStore(":memory:")
    asyncio.run(start_command(empty, OWNER))
    empty_reply = list_job_searches_command(empty, OWNER)
    assert empty_reply == [EMPTY_SEARCHES_TEXT]
    store = _one_search_store()
    search_id = store.list_searches()[0].id
    store.cancel_search(search_id)
    reply = list_job_searches_command(store, OWNER)
    assert reply != []
    assert "cancel" in "\n".join(reply).lower()


def test_list_job_searches_from_foreign_chat_is_ignored() -> None:
    store = _one_search_store()
    assert list_job_searches_command(store, FOREIGN) == []


def test_list_job_search_chunks_long_lists() -> None:
    # Regression (/list-job-search can exceed Telegram's 4096-char
    # limit): a long search list is packed into several messages, each
    # within the limit, with no search lost or cut in half.
    store = SqliteStore(":memory:")
    asyncio.run(start_command(store, OWNER))
    cid = store.upsert_criteria("many roles")
    for i in range(300):
        store.add_search(
            cid,
            SearchParameters(["linkedin", "indeed"], f"go engineer {i}", "Cairo"),
        )

    reply = list_job_searches_command(store, OWNER)

    assert len(reply) > 1  # 300 searches cannot fit one message
    assert all(1 <= len(text) <= 4096 for text in reply)
    assert "300 job searches:" in reply[0]
    # Nothing is lost or split mid-id: every search id sits intact in a
    # message (ids are hex, so they contain no newline).
    ids = [search.id for search in store.list_searches()]
    assert all(search_id in "\n".join(reply) for search_id in ids)
    # No chunk boundary ever falls inside a search block: every message
    # but the last ends with a complete block (its last line).
    assert all(
        text.rsplit("\n", 1)[-1].startswith("  job_type:")
        for text in reply[:-1]
    )


def test_dispatcher_list_job_search_sends_every_chunk() -> None:
    # The handler wiring: every chunk of a long list goes out as its own
    # Telegram message.
    store = SqliteStore(":memory:")
    asyncio.run(start_command(store, OWNER))
    cid = store.upsert_criteria("many roles")
    for i in range(300):
        store.add_search(
            cid,
            SearchParameters(["linkedin", "indeed"], f"go engineer {i}", "Cairo"),
        )
    session = MockedSession()
    bot = Bot(TOKEN, session=session)
    dp = build_dispatcher(store, StubLLM())

    asyncio.run(dp.feed_update(bot, make_update(bot, OWNER, text="/list-job-search")))

    replies = [r for r in session.requests if isinstance(r, SendMessage)]
    assert len(replies) == len(list_job_searches_command(store, OWNER))
    assert all(1 <= len(r.text or "") <= 4096 for r in replies)


# --- /set-job-search-keywords -----------------------------------------------


def test_set_keywords_parses_and_updates(tmp_path: Path) -> None:
    db = str(tmp_path / "keywords.db")
    store = _one_search_store(db)
    search_id = store.list_searches()[0].id
    reply = asyncio.run(
        set_job_search_keywords_command(
            store, OWNER, f"{search_id} search_term=golang hours_old=24"
        )
    )
    assert reply is not None
    # The overrides take effect: the persisted params (what poll_one
    # scrapes with) carry them, unspecified fields untouched.
    search = store.list_searches()[0]
    assert search.params.search_term == "golang"
    assert search.params.hours_old == 24
    assert search.params.site_name == ["linkedin", "indeed"]
    assert search.params.location == "Egypt"
    assert _fetch_keywords(db, search_id) == {
        "search_term": "golang",
        "hours_old": 24,
    }


def test_set_keywords_plain_string_replaces_term(tmp_path: Path) -> None:
    # /set-job-search-keywords <id> senior backend golang: the text after
    # the id is the new search_term verbatim.
    db = str(tmp_path / "plain-keywords.db")
    store = _one_search_store(db)
    search_id = store.list_searches()[0].id
    reply = asyncio.run(
        set_job_search_keywords_command(
            store, OWNER, f"{search_id} senior backend golang"
        )
    )
    assert reply is not None
    search = store.list_searches()[0]
    assert search.params.search_term == "senior backend golang"
    assert search.params.site_name == ["linkedin", "indeed"]
    assert _fetch_keywords(db, search_id) == {"search_term": "senior backend golang"}


def test_set_keywords_mixed_tokens_get_usage(tmp_path: Path) -> None:
    # Mixing plain tokens with key=value tokens is ambiguous: usage hint.
    db = str(tmp_path / "mixed-keywords.db")
    store = _one_search_store(db)
    search_id = store.list_searches()[0].id
    reply = asyncio.run(
        set_job_search_keywords_command(
            store, OWNER, f"{search_id} golang hours_old=24"
        )
    )
    assert reply is not None
    assert "usage" in reply.lower()
    assert store.list_searches()[0].params.search_term == "go engineer"
    assert _fetch_keywords(db, search_id) == {}


def test_set_keywords_unknown_field_reports_error(tmp_path: Path) -> None:
    # An override naming a non-overridable field fails loudly instead of
    # silently doing nothing.
    db = str(tmp_path / "unknown-field.db")
    store = _one_search_store(db)
    search_id = store.list_searches()[0].id
    reply = asyncio.run(
        set_job_search_keywords_command(store, OWNER, f"{search_id} bogus=golang")
    )
    assert reply is not None
    assert "bogus" in reply
    assert store.list_searches()[0].params.search_term == "go engineer"
    assert _fetch_keywords(db, search_id) == {}


def test_set_keywords_usage_on_bad_args(tmp_path: Path) -> None:
    db = str(tmp_path / "bad-args.db")
    store = _one_search_store(db)
    search_id = store.list_searches()[0].id
    for bad in ("", search_id, f"{search_id} search_term=golang bogus-token"):
        reply = asyncio.run(set_job_search_keywords_command(store, OWNER, bad))
        assert reply is not None
        assert "usage" in reply.lower()
    assert _fetch_keywords(db, search_id) == {}  # untouched


def test_set_keywords_from_foreign_chat_is_ignored(tmp_path: Path) -> None:
    db = str(tmp_path / "foreign-keywords.db")
    store = _one_search_store(db)
    search_id = store.list_searches()[0].id
    reply = asyncio.run(
        set_job_search_keywords_command(store, FOREIGN, f"{search_id} hours_old=24")
    )
    assert reply is None
    assert _fetch_keywords(db, search_id) == {}


def test_set_keywords_unknown_id_reports() -> None:
    store = _one_search_store()
    reply = asyncio.run(
        set_job_search_keywords_command(store, OWNER, "no-such-id hours_old=24")
    )
    assert reply is not None
    assert "unknown" in reply.lower()


# --- /cancel-job-search -----------------------------------------------------


def test_cancel_disables_search() -> None:
    store = _one_search_store()
    search_id = store.list_searches()[0].id
    reply = cancel_job_search_command(store, OWNER, search_id)
    assert reply is not None
    assert store.list_searches()[0].enabled is False


def test_cancel_unknown_id_reports() -> None:
    store = _one_search_store()
    reply = cancel_job_search_command(store, OWNER, "no-such-id")
    assert reply is not None
    assert "unknown" in reply.lower()
    assert store.list_searches()[0].enabled is True


def test_cancel_from_foreign_chat_is_ignored() -> None:
    store = _one_search_store()
    search_id = store.list_searches()[0].id
    assert cancel_job_search_command(store, FOREIGN, search_id) is None
    assert store.list_searches()[0].enabled is True


# --- dispatcher wiring ------------------------------------------------------


def test_unknown_chat_ignored() -> None:
    # The key single-user test: register owner A, drive messages from B,
    # assert B's messages produce neither replies nor store mutations.
    store = _one_search_store()
    search_id = store.list_searches()[0].id
    before = store.list_searches()
    assert store.get_active_chat_id() == OWNER

    session = MockedSession()
    bot = Bot(TOKEN, session=session)
    dp = build_dispatcher(store, StubLLM())
    for text in (
        "/start",
        f"/cancel-job-search {search_id}",
        "/list-job-search",
        "/set-criteria hacker roles",
        f"/set-job-search-keywords {search_id} hours_old=24",
    ):
        asyncio.run(dp.feed_update(bot, make_update(bot, FOREIGN, text=text)))

    assert store.get_active_chat_id() == OWNER
    assert store.list_searches() == before
    assert session.requests == []  # no reply was even attempted


def test_foreign_set_criteria_document_not_downloaded() -> None:
    # Regression: the ownership gate must run BEFORE the document download,
    # so a foreign chat's /set-criteria with an attached document causes no
    # GetFile, no download, no extraction, no LLM call, and no store change.
    store = _one_search_store()
    before = store.list_searches()
    session = MockedSession()
    session.files["file-1"] = _docx_bytes(["hacker resume"])
    bot = Bot(TOKEN, session=session)
    llm = StubLLM(TranslatedStructure(regions=["Egypt"]))
    dp = build_dispatcher(store, llm)
    asyncio.run(
        dp.feed_update(
            bot,
            make_update(
                bot,
                FOREIGN,
                caption="/set-criteria go roles",
                document={
                    "file_id": "file-1",
                    "file_unique_id": "file-1",
                    "file_name": "resume.docx",
                },
            ),
        )
    )
    assert session.requests == []  # no GetFile / download was attempted
    assert llm.calls == []  # no extraction fed into a translation call
    assert store.get_active_chat_id() == OWNER
    assert store.list_searches() == before


def test_dispatcher_start_replies_to_owner() -> None:
    store = SqliteStore(":memory:")
    session = MockedSession()
    bot = Bot(TOKEN, session=session)
    dp = build_dispatcher(store, StubLLM())
    asyncio.run(dp.feed_update(bot, make_update(bot, OWNER, text="/start")))
    assert store.get_active_chat_id() == OWNER
    assert len(session.requests) == 1
    request = session.requests[0]
    assert isinstance(request, SendMessage)
    assert request.chat_id == OWNER
    assert request.text is not None and request.text.strip() != ""


def test_dispatcher_set_criteria_with_document() -> None:
    store = SqliteStore(":memory:")
    asyncio.run(start_command(store, OWNER))
    session = MockedSession()
    session.files["file-1"] = _docx_bytes(["Golang engineer"])
    bot = Bot(TOKEN, session=session)
    llm = StubLLM(TranslatedStructure(regions=["Egypt"], stacks=["go"]))
    dp = build_dispatcher(store, llm)
    asyncio.run(
        dp.feed_update(
            bot,
            make_update(
                bot,
                OWNER,
                caption="/set-criteria go roles",
                document={
                    "file_id": "file-1",
                    "file_unique_id": "file-1",
                    "file_name": "resume.docx",
                },
            ),
        )
    )
    assert llm.calls == [("go roles", "Golang engineer")]
    assert len(store.list_searches()) == 1
    assert any(isinstance(request, SendMessage) for request in session.requests)


def test_dispatcher_set_criteria_download_failure_gets_friendly_reply() -> None:
    # Regression (download failures were silent): a Telegram download
    # error must not kill the handler — the owner gets one short
    # friendly reply instead of nothing.
    store = _one_search_store()
    session = FailingDownloadSession()
    bot = Bot(TOKEN, session=session)
    dp = build_dispatcher(store, StubLLM())

    asyncio.run(
        dp.feed_update(
            bot,
            make_update(
                bot,
                OWNER,
                caption="/set-criteria go roles",
                document={
                    "file_id": "file-1",
                    "file_unique_id": "file-1",
                    "file_name": "resume.docx",
                },
            ),
        )
    )

    replies = [r for r in session.requests if isinstance(r, SendMessage)]
    assert len(replies) == 1
    assert "resume" in (replies[0].text or "").lower()
    assert len(store.list_searches()) == 1  # nothing was created


def test_download_resume_returns_filename_and_bytes() -> None:
    session = MockedSession()
    session.files["file-1"] = b"raw resume bytes"
    bot = Bot(TOKEN, session=session)
    document = Document(
        file_id="file-1", file_unique_id="file-1", file_name="resume.pdf"
    )
    filename, data = asyncio.run(download_resume(bot, document))
    assert filename == "resume.pdf"
    assert data == b"raw resume bytes"
