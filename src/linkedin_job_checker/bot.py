"""Telegram bot: single-user command surface on top of aiogram.

The command bodies are plain ``(store, ...)`` functions — free of aiogram
types — so they are unit-testable without a Telegram server. The
single-user rule is enforced inside every command body: each takes the
sender's ``chat_id`` and returns either an ignorable empty result
(``None``, or ``[]`` from :func:`list_job_searches_command`) whenever
the sender is not the registered owner. :func:`build_dispatcher` wires
the bodies into an aiogram ``Dispatcher`` and :func:`build_bot`
additionally constructs the ``Bot``.
"""

from __future__ import annotations

import io
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.filters import Command, CommandObject
from aiogram.types import Document, Message

from linkedin_job_checker.async_boundary import run_blocking
from linkedin_job_checker.config import Config
from linkedin_job_checker.llm import LLMResponseError
from linkedin_job_checker.resume import extract_resume_text
from linkedin_job_checker.searches import (
    Translator,
    create_searches_from_criteria,
    update_keywords,
)
from linkedin_job_checker.store import Search, Store

#: Greeting for the first-ever registration.
WELCOME_TEXT = (
    "Hi! You are registered. Send /set-criteria to describe the roles "
    "you want (attach a resume to the same message to sharpen the search)."
)
#: Short reply when the already-active owner re-sends /start.
ALREADY_REGISTERED_TEXT = "You are already registered."

#: Short friendly replies for failed /set-criteria attempts: the LLM
#: (after its own retry) or the network made the criteria unusable, and
#: a resume that cannot be downloaded is unusable too. Better one short
#: reply than silence.
CRITERIA_FAILED_TEXT = (
    "Couldn't interpret your criteria — please rephrase and try again."
)
RESUME_DOWNLOAD_FAILED_TEXT = (
    "Couldn't download the attached resume — please send it again."
)

#: Reply shapes for the empty/invalid argument cases.
USAGE_CANCEL_TEXT = "Usage: /cancel-job-search <search-id>"
UNKNOWN_SEARCH_TEXT = "Unknown job search id: {search_id}"
EMPTY_SEARCHES_TEXT = "No job searches yet. Send /set-criteria to create some."

#: Telegram's hard limit on one message's length; a longer /list-job-search
#: report is packed into several messages instead of being rejected.
_MAX_MESSAGE_LEN = 4096

#: Appended when a single oversized block had to be cut to fit.
_ELLIPSIS = "…"


def is_owner(store: Store, chat_id: int) -> bool:
    """Whether ``chat_id`` is the chat that owns this bot, if any does."""
    active = store.get_active_chat_id()
    return active is not None and active == chat_id


async def start_command(store: Store, chat_id: int) -> str | None:
    """Claim the bot for ``chat_id``; ``None`` when a foreign chat calls.

    The first chat to register greets; the same chat re-registering gets a
    short "already registered" reply; any other chat is ignored.
    """
    already = store.get_active_chat_id() is not None
    if not store.register_user(chat_id):
        return None
    return ALREADY_REGISTERED_TEXT if already else WELCOME_TEXT


async def set_criteria_command(
    store: Store,
    llm: Translator,
    chat_id: int,
    criteria_text: str,
    resume_file: tuple[str, bytes] | None,
) -> str | None:
    """Create searches from criteria text plus an optional resume file.

    ``resume_file`` is ``(filename, bytes)``; its text is extracted off the
    event loop and passed to the translator as extra context. A message
    with neither criteria text nor document gets a short usage hint. A
    translation failure — the LLM returned garbage twice
    (:class:`~linkedin_job_checker.llm.LLMResponseError`) or OpenRouter is
    unreachable (HTTP/URL errors) — leaves nothing created and gets a
    short friendly reply instead of silence.
    """
    if not is_owner(store, chat_id):
        return None
    try:
        criteria = criteria_text.strip()
        resume_text = ""
        if resume_file is not None:
            filename, data = resume_file
            resume_text = await run_blocking(extract_resume_text, filename, data)
        if not criteria and not resume_text:
            return (
                "Send /set-criteria <criteria>, optionally with a resume "
                "document attached to the same message."
            )
        search_ids = await create_searches_from_criteria(
            store, llm, criteria, resume_text or None
        )
    except (LLMResponseError, OSError):
        # ``translate`` already retried once on a bad response, so this is
        # a persistent failure or an outage: friendly reply, nothing lost.
        return CRITERIA_FAILED_TEXT
    return f"Created {len(search_ids)} job searches."


def list_job_searches_command(store: Store, chat_id: int) -> list[str]:
    """List every search with its id, state, and resolved parameters.

    The report is packed into one or more messages, each within
    Telegram's 4096-character limit, so a long search list is delivered
    in full — as several messages — instead of being rejected or
    truncated. A search block is never cut in half (a single oversized
    block is hard-truncated with an ellipsis so the message still fits).
    """
    if not is_owner(store, chat_id):
        return []
    searches = store.list_searches()
    if not searches:
        return [EMPTY_SEARCHES_TEXT]
    blocks = [f"{len(searches)} job searches:"]
    blocks += [_format_search(search) for search in searches]
    return _pack_blocks(blocks, _MAX_MESSAGE_LEN)


def _pack_blocks(blocks: list[str], limit: int) -> list[str]:
    """Greedily pack ``blocks`` into messages of at most ``limit`` chars.

    Blocks are joined with newlines; a block is never split across
    messages, and a single block longer than ``limit`` is hard-truncated
    (with a trailing ellipsis) so every message always fits.
    """
    messages: list[str] = []
    current: list[str] = []
    used = 0
    for block in blocks:
        if len(block) + len(_ELLIPSIS) > limit:
            block = block[: limit - len(_ELLIPSIS)] + _ELLIPSIS
        cost = len(block) + (1 if current else 0)  # the "\n" separator
        if current and used + cost > limit:
            messages.append("\n".join(current))
            current, used = [], 0
            cost = len(block)
        current.append(block)
        used += cost
    if current:
        messages.append("\n".join(current))
    return messages


def _format_search(search: Search) -> str:
    """One search as ``id [state]`` plus its concrete parameters."""
    params = search.params
    state = "enabled" if search.enabled else "cancelled"
    return (
        f"{search.id} [{state}]\n"
        f"  search_term: {params.search_term}\n"
        f"  location: {params.location or '(any)'}\n"
        f"  sites: {', '.join(params.site_name)}\n"
        f"  job_type: {params.job_type or '-'}; remote: {params.is_remote}"
    )


async def set_job_search_keywords_command(
    store: Store, chat_id: int, args: str
) -> str | None:
    """Overwrite one search's keywords: ``<id> <keywords>`` or ``<id> <k=v>``."""
    if not is_owner(store, chat_id):
        return None
    parsed = _parse_keywords_args(args)
    if parsed is None:
        return (
            "Usage: /set-job-search-keywords <search-id> <keywords>\n"
            "Example: /set-job-search-keywords <id> senior backend golang\n"
            "or: /set-job-search-keywords <id> search_term=golang hours_old=24"
        )
    search_id, keywords = parsed
    if not _search_exists(store, search_id):
        return UNKNOWN_SEARCH_TEXT.format(search_id=search_id)
    try:
        await update_keywords(store, search_id, keywords)
    except ValueError as error:  # unknown keyword fields / bad values
        return f"Could not update keywords for {search_id}: {error}"
    return f"Updated keywords for {search_id}."


def _parse_keywords_args(args: str) -> tuple[str, str | dict[str, Any]] | None:
    """Parse ``<id> <keywords>`` into ``(search_id, keywords)``.

    Two accepted shapes. ``key=value`` tokens — every token after the id
    carrying ``=`` — build a dict (whitespace-split, so values may not
    contain spaces). Otherwise the whole remainder after the id is the
    new ``search_term`` verbatim. Mixing the two shapes, a bare id, or
    empty input returns ``None``.
    """
    tokens = args.split()
    if len(tokens) < 2:
        return None
    search_id, rest = tokens[0], tokens[1:]
    if all("=" in token for token in rest):
        keywords: dict[str, Any] = {}
        for token in rest:
            key, sep, value = token.partition("=")
            if not sep or not key:
                return None
            keywords[key] = _coerce_keyword_value(value)
        return search_id, keywords
    if any("=" in token for token in rest):
        return None  # mixed key=value and plain tokens
    return search_id, " ".join(rest)


def _coerce_keyword_value(value: str) -> Any:
    """Coerce a keyword value: true/false, integers, else keep the string."""
    if value == "true":
        return True
    if value == "false":
        return False
    try:
        return int(value)
    except ValueError:
        return value


def _search_exists(store: Store, search_id: str) -> bool:
    """Whether ``search_id`` is a known search row."""
    return any(search.id == search_id for search in store.list_searches())


def cancel_job_search_command(store: Store, chat_id: int, search_id: str) -> str | None:
    """Disable one search, keeping its dedup history."""
    if not is_owner(store, chat_id):
        return None
    if not search_id:
        return USAGE_CANCEL_TEXT
    if not _search_exists(store, search_id):
        return UNKNOWN_SEARCH_TEXT.format(search_id=search_id)
    store.cancel_search(search_id)
    return f"Cancelled job search {search_id}."


async def download_resume(bot: Bot, document: Document) -> tuple[str, bytes]:
    """Download the document's bytes: ``(filename, data)``."""
    destination = io.BytesIO()
    await bot.download(document, destination=destination)
    return document.file_name or "resume", destination.getvalue()


def build_dispatcher(store: Store, llm: Translator) -> Dispatcher:
    """Wire the command bodies into an aiogram ``Dispatcher``."""
    dp = Dispatcher()
    dp["store"] = store
    dp["llm"] = llm

    @dp.message(Command("start"))
    async def start_handler(message: Message, store: Store) -> None:
        reply = await start_command(store, message.chat.id)
        if reply is not None:
            await message.answer(reply)

    @dp.message(Command("set-criteria"))
    async def set_criteria_handler(
        message: Message,
        bot: Bot,
        command: CommandObject,
        store: Store,
        llm: Translator,
    ) -> None:
        # Ownership first: a foreign chat must not trigger the document
        # download (GetFile) that precedes the command body's own guard.
        if not is_owner(store, message.chat.id):
            return
        resume_file = None
        if message.document is not None:
            try:
                resume_file = await download_resume(bot, message.document)
            except Exception:
                # A Telegram download failure (network, API, decode) must
                # not kill the handler — the owner gets a friendly reply.
                await message.answer(RESUME_DOWNLOAD_FAILED_TEXT)
                return
        reply = await set_criteria_command(
            store, llm, message.chat.id, command.args or "", resume_file
        )
        if reply is not None:
            await message.answer(reply)

    @dp.message(Command("list-job-search"))
    async def list_handler(message: Message, store: Store) -> None:
        for text in list_job_searches_command(store, message.chat.id):
            await message.answer(text)

    @dp.message(Command("set-job-search-keywords"))
    async def set_keywords_handler(
        message: Message, command: CommandObject, store: Store
    ) -> None:
        reply = await set_job_search_keywords_command(
            store, message.chat.id, command.args or ""
        )
        if reply is not None:
            await message.answer(reply)

    @dp.message(Command("cancel-job-search"))
    async def cancel_handler(
        message: Message, command: CommandObject, store: Store
    ) -> None:
        reply = cancel_job_search_command(
            store, message.chat.id, (command.args or "").strip()
        )
        if reply is not None:
            await message.answer(reply)

    return dp


def build_bot(
    config: Config, store: Store, llm: Translator, session: BaseSession | None = None
) -> tuple[Bot, Dispatcher]:
    """Build the ``Bot`` and command-wired ``Dispatcher`` pair.

    ``session`` lets tests inject a recording session; production leaves
    it ``None`` for aiogram's default HTTP session.
    """
    bot = Bot(config.telegram_bot_token, session=session)
    return bot, build_dispatcher(store, llm)
