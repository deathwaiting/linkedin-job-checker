"""OpenRouter LLM client.

Both LLM call sites go through :class:`LLMClient`:

* :meth:`LLMClient.translate` turns the user's natural-language criteria
  (plus optional resume text) into a bounded
  :class:`~linkedin_job_checker.models.TranslatedStructure`;
* :meth:`LLMClient.judge` decides whether one scraped job description
  suits the fixed criteria, returning ``(suitable, reason)``.

Requests go to OpenRouter's OpenAI-compatible chat-completions endpoint.
The HTTP call is a plain synchronous function (:func:`_chat_completions`)
and is always run through
:func:`~linkedin_job_checker.async_boundary.run_blocking`, so the bot's
single asyncio loop never stalls on network I/O.
"""

from __future__ import annotations

import json
import urllib.request
from typing import Any

from pydantic import BaseModel, ValidationError

from linkedin_job_checker.async_boundary import run_blocking
from linkedin_job_checker.config import Config
from linkedin_job_checker.models import ALLOWED_BOARDS, TranslatedStructure

#: OpenRouter's chat-completions endpoint, relative to the configurable
#: ``OPENROUTER_API_BASE`` (defaults to ``https://openrouter.ai/api/v1``).
CHAT_COMPLETIONS_PATH = "/chat/completions"
#: HTTP timeout, in seconds, for one chat-completions request.
HTTP_TIMEOUT_SECONDS = 60
#: Attempts for ``translate``: one call plus exactly one retry on a
#: response that fails to JSON-parse or validate.
_TRANSLATE_ATTEMPTS = 2


class LLMResponseError(Exception):
    """An LLM response could not be parsed into the expected shape."""


class _Verdict(BaseModel):
    """The exact JSON object the judge prompt demands."""

    suitable: bool
    reason: str


_BOARD_ALLOW_LIST = ", ".join(f'"{board}"' for board in sorted(ALLOWED_BOARDS))

_JUDGE_SYSTEM = "\n".join(
    [
        "You judge whether one job posting suits a job seeker's job-search criteria.",
        "Respond with exactly one JSON object and nothing else - no prose,",
        "no markdown fences.",
        'Object shape: {"suitable": <true|false>, "reason": "<one short sentence>"}.',
        '"suitable" is true only if the posting genuinely matches the criteria.',
    ]
)

_TRANSLATE_SYSTEM = "\n".join(
    [
        "You turn a job seeker's natural-language job-search criteria into a JSON",
        "filter. Respond with exactly one JSON object and nothing else - no prose,",
        "no markdown fences.",
        'Object shape: {"boards": [<board>, ...], "regions": [<place>, ...],',
        '"stacks": [<technology>, ...], "remote_modes": [<mode>, ...],',
        '"seniority": <level or null>, "title_hint": <job-title fragment or null>}.',
        f'"boards" may only contain: {_BOARD_ALLOW_LIST}.',
        '"regions" are place names; "stacks" are technologies or roles;',
        '"remote_modes" are like "remote", "hybrid", "onsite"; "seniority" is like',
        '"senior", "junior". Never guess: prefer an empty list or null.',
    ]
)


class LLMClient:
    """OpenRouter chat-completions client: criteria translation and judging."""

    def __init__(self, source: Config | str, model: str | None = None) -> None:
        """Create a client from a ``Config``, or from an ``(api_key, model)`` pair.

        Raises:
            TypeError: ``source`` is a bare api-key string without ``model``.
        """
        if isinstance(source, Config):
            if model is not None:
                raise TypeError("model must not be passed when source is a Config")
            self._api_key = source.openrouter_api_key
            self._model = source.openrouter_model
            self._api_base = source.openrouter_api_base.rstrip("/")
        else:
            if model is None:
                raise TypeError("model is required when source is an api key")
            self._api_key = source
            self._model = model
            from linkedin_job_checker.config import DEFAULT_OPENROUTER_API_BASE

            self._api_base = DEFAULT_OPENROUTER_API_BASE

    async def translate(self, criteria: str, resume: str | None) -> TranslatedStructure:
        """Translate ``criteria`` (plus optional ``resume`` text) into a structure.

        A response that fails to JSON-parse or to validate against
        :class:`TranslatedStructure` is retried once; a second bad response
        raises :class:`LLMResponseError`.
        """
        messages = _translate_messages(criteria, resume)
        error: Exception | None = None
        for _ in range(_TRANSLATE_ATTEMPTS):
            try:
                content = await self._complete(messages)
                return TranslatedStructure.model_validate(_parse_json(content))
            except (LLMResponseError, ValidationError) as exc:
                error = exc
        raise LLMResponseError(
            f"translate: no valid TranslatedStructure after "
            f"{_TRANSLATE_ATTEMPTS} attempts: {error}"
        ) from error

    async def judge(self, description: str, criteria: str) -> tuple[bool, str]:
        """Judge whether ``description`` suits ``criteria``: ``(suitable, reason)``.

        The model must answer with JSON matching :class:`_Verdict`; anything
        else raises :class:`LLMResponseError` (judge never retries).
        """
        messages = _judge_messages(description, criteria)
        try:
            content = await self._complete(messages)
            verdict = _Verdict.model_validate(_parse_json(content))
        except ValidationError as exc:
            raise LLMResponseError(f"judge: unexpected verdict JSON: {exc}") from exc
        return verdict.suitable, verdict.reason

    async def _complete(self, messages: list[dict[str, str]]) -> str:
        """Run one blocking chat completion off the event loop."""
        return await run_blocking(
            _chat_completions, self._api_key, self._model, self._api_base, messages
        )


def _translate_messages(criteria: str, resume: str | None) -> list[dict[str, str]]:
    """Build the translate messages: criteria plus optional resume context."""
    user = f"Job-seeker criteria:\n{criteria}"
    if resume:
        user += f"\n\nResume text (extra context):\n{resume}"
    return [
        {"role": "system", "content": _TRANSLATE_SYSTEM},
        {"role": "user", "content": f"{user}\n\nReturn the JSON object now."},
    ]


def _judge_messages(description: str, criteria: str) -> list[dict[str, str]]:
    """Build the judge messages: the posting under judgment plus the criteria."""
    user = "\n".join(
        [
            "Job-search criteria:",
            criteria,
            "",
            "Job posting description:",
            description,
            "",
            "Return the JSON object now.",
        ]
    )
    return [
        {"role": "system", "content": _JUDGE_SYSTEM},
        {"role": "user", "content": user},
    ]


def _strip_code_fence(text: str) -> str:
    """Drop a ```` ``` ````/```` ```json ```` wrapper, if present."""
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    body = stripped[3:]
    newline = body.find("\n")
    if newline != -1:
        body = body[newline + 1 :]
    body = body.strip()
    if body.endswith("```"):
        body = body[:-3].rstrip()
    return body


def _parse_json(text: str) -> Any:
    """Best-effort JSON decode of one LLM message.

    Handles the shapes models emit despite the "JSON only" instruction:
    the bare object, the same object wrapped in a ```` ```json ```` fence,
    and (via the outermost ``{...}`` slice) an object with stray prose
    around it.

    Raises:
        LLMResponseError: nothing JSON-decodable was found.
    """
    stripped = _strip_code_fence(text)
    candidates = [stripped]
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        candidates.append(stripped[start : end + 1])
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue
    raise LLMResponseError(f"LLM response is not JSON: {text!r}")


def _assistant_content(body: Any) -> str:
    """Pull the assistant message text out of a chat-completions response body.

    Raises:
        LLMResponseError: the body is not the expected envelope shape.
    """
    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMResponseError(
            f"unexpected chat-completions response body: {body!r}"
        ) from exc
    if not isinstance(content, str):
        raise LLMResponseError(f"assistant content is not a string: {content!r}")
    return content


def _chat_completions(
    api_key: str, model: str, api_base: str, messages: list[dict[str, str]]
) -> str:
    """POST one chat-completions request to OpenRouter (blocking).

    Synchronous on purpose: callers must run it through
    :func:`~linkedin_job_checker.async_boundary.run_blocking`. Transport
    errors (including ``HTTPError`` for non-2xx statuses) propagate to the
    awaiting caller unchanged.
    """
    request = urllib.request.Request(
        api_base + CHAT_COMPLETIONS_PATH,
        data=json.dumps(
            {
                "model": model,
                "messages": messages,
                "response_format": {"type": "json_object"},
            }
        ).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
        raw = response.read()
    return _assistant_content(json.loads(raw.decode("utf-8")))
