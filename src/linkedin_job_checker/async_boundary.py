"""Async blocking-call boundary.

The bot is a single asyncio process, so any blocking call — a JobSpy
scrape, an LLM HTTP request, DOCX/PDF parsing — would stall the event
loop and freeze Telegram replies. :func:`run_blocking` is the one
sanctioned way to run such work: business code always awaits it instead
of calling the blocking function directly.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, TypeVar

R = TypeVar("R")


async def run_blocking(fn: Callable[..., R], *args: Any, **kwargs: Any) -> R:
    """Run blocking ``fn(*args, **kwargs)`` in a worker thread.

    Delegates to :func:`asyncio.to_thread`, returning its result and
    letting its exceptions (including ones raised inside ``fn``)
    propagate to the awaiting caller.
    """
    return await asyncio.to_thread(fn, *args, **kwargs)
