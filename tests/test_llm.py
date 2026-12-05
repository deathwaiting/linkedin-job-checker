"""Tests for the OpenRouter LLM client."""

import asyncio
import json
import urllib.request

import pytest

from linkedin_job_checker import llm
from linkedin_job_checker.config import Config
from linkedin_job_checker.llm import LLMClient, LLMResponseError
from linkedin_job_checker.models import TranslatedStructure

#: A canned, fully-populated ``TranslatedStructure`` payload.
STRUCTURE_JSON = (
    '{"boards": ["linkedin", "indeed"], "regions": ["Egypt"], '
    '"stacks": ["Go"], "remote_modes": ["remote"], '
    '"seniority": "senior", "title_hint": "backend engineer"}'
)


def _patch_chat(monkeypatch, responses):
    """Replace ``llm._chat_completions`` (the HTTP post) with a canned recorder.

    Each canned response is consumed in order; the returned call log records
    one ``(api_key, model, api_base, messages)`` tuple per request, so tests
    can pin the request count (translate retries exactly once, judge never).
    """
    calls = []

    def fake_chat(api_key, model, api_base, messages):
        calls.append((api_key, model, api_base, messages))
        if not responses:
            raise AssertionError("unexpected extra LLM call")
        return responses.pop(0)

    monkeypatch.setattr(llm, "_chat_completions", fake_chat)
    return calls


def test_judge_parses_json(monkeypatch):
    # The brief's authoritative test: the HTTP post is monkeypatched to a
    # canned json {"suitable": true, "reason": "x"}.
    _patch_chat(monkeypatch, ['{"suitable": true, "reason": "x"}'])
    client = LLMClient("test-key", "test-model")
    ok, reason = asyncio.run(client.judge("desc", "criteria"))
    assert (ok, reason) == (True, "x")


def test_judge_parses_fenced_json(monkeypatch):
    # Models wrap payloads in ``` fences despite the prompt; extraction
    # must strip the wrapper defensively.
    fenced = '```json\n{"suitable": false, "reason": "y"}\n```'
    _patch_chat(monkeypatch, [fenced])
    client = LLMClient("test-key", "test-model")
    assert asyncio.run(client.judge("desc", "criteria")) == (False, "y")


def test_judge_raises_when_response_is_not_json(monkeypatch):
    # Judge never retries: a non-JSON response raises after one call.
    calls = _patch_chat(monkeypatch, ["no json here"])
    client = LLMClient("test-key", "test-model")
    with pytest.raises(LLMResponseError):
        asyncio.run(client.judge("desc", "criteria"))
    assert len(calls) == 1


def test_judge_raises_on_wrong_schema(monkeypatch):
    # Valid JSON that is not {"suitable": bool, "reason": str} raises.
    _patch_chat(monkeypatch, ['{"suitable": true}'])
    client = LLMClient("test-key", "test-model")
    with pytest.raises(LLMResponseError):
        asyncio.run(client.judge("desc", "criteria"))


def test_translate_parses_valid_structure(monkeypatch):
    _patch_chat(monkeypatch, [STRUCTURE_JSON])
    client = LLMClient("test-key", "test-model")
    structure = asyncio.run(client.translate("senior Go roles in Egypt", None))
    assert structure == TranslatedStructure(
        boards=["linkedin", "indeed"],
        regions=["Egypt"],
        stacks=["Go"],
        remote_modes=["remote"],
        seniority="senior",
        title_hint="backend engineer",
    )


def test_translate_sends_criteria_and_resume_in_messages(monkeypatch):
    calls = _patch_chat(monkeypatch, [STRUCTURE_JSON])
    client = LLMClient("test-key", "test-model")
    asyncio.run(client.translate("go roles", "Golang developer, 5 years"))
    _api_key, _model, _api_base, messages = calls[0]
    user = messages[-1]["content"]
    assert "go roles" in user
    assert "Golang developer, 5 years" in user


def test_translate_recovers_on_second_attempt(monkeypatch):
    calls = _patch_chat(monkeypatch, ["garbage", STRUCTURE_JSON])
    client = LLMClient("test-key", "test-model")
    structure = asyncio.run(client.translate("criteria", None))
    assert structure.title_hint == "backend engineer"
    assert len(calls) == 2


def test_translate_retries_once_on_malformed_then_raises(monkeypatch):
    calls = _patch_chat(monkeypatch, ["not json", "still not json"])
    client = LLMClient("test-key", "test-model")
    with pytest.raises(LLMResponseError):
        asyncio.run(client.translate("criteria", None))
    assert len(calls) == 2


def test_translate_retries_once_on_schema_violation_then_raises(monkeypatch):
    # JSON that parses but violates the board allow-list is a validation
    # failure: one retry, then raise.
    bad = (
        '{"boards": ["monster"], "regions": [], "stacks": [], '
        '"remote_modes": [], "seniority": null, "title_hint": null}'
    )
    calls = _patch_chat(monkeypatch, [bad, bad])
    client = LLMClient("test-key", "test-model")
    with pytest.raises(LLMResponseError):
        asyncio.run(client.translate("criteria", None))
    assert len(calls) == 2


def test_client_from_config_forwards_key_and_model(monkeypatch):
    config = Config(
        telegram_bot_token="t",
        openrouter_api_key="key-1",
        openrouter_model="model-1",
    )
    calls = _patch_chat(monkeypatch, ['{"suitable": true, "reason": "x"}'])
    client = LLMClient(config)
    asyncio.run(client.judge("desc", "criteria"))
    api_key, model, api_base, _messages = calls[0]
    assert api_key == "key-1"
    assert model == "model-1"
    assert api_base == "https://openrouter.ai/api/v1"


def test_client_forwards_custom_api_base(monkeypatch):
    config = Config(
        telegram_bot_token="t",
        openrouter_api_key="key-1",
        openrouter_model="model-1",
        openrouter_api_base="https://proxy.example.com/openrouter/v1/",
    )
    calls = _patch_chat(monkeypatch, ['{"suitable": true, "reason": "x"}'])
    client = LLMClient(config)
    asyncio.run(client.judge("desc", "criteria"))
    _api_key, _model, api_base, _messages = calls[0]
    # trailing slash normalized away
    assert api_base == "https://proxy.example.com/openrouter/v1"


def test_chat_completions_composes_url_from_base():
    url = "https://openrouter.ai/api/v1" + llm.CHAT_COMPLETIONS_PATH
    assert url == "https://openrouter.ai/api/v1/chat/completions"


def test_client_rejects_api_key_without_model():
    with pytest.raises(TypeError):
        LLMClient("key-only")


def test_chat_completions_posts_openai_compatible_request(monkeypatch):
    # Pins the wire contract: OpenRouter URL, Bearer auth, model and
    # json response_format in the body, and the envelope extraction.
    captured = {}

    class FakeResponse:
        def __init__(self, body):
            self.body = body

        def read(self):
            return json.dumps(self.body).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["headers"] = dict(request.headers)
        captured["timeout"] = timeout
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return FakeResponse({"choices": [{"message": {"content": "hi"}}]})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    content = llm._chat_completions(
        "key-9",
        "model-9",
        "https://openrouter.ai/api/v1",
        [{"role": "user", "content": "hi"}],
    )

    assert content == "hi"
    assert captured["url"] == "https://openrouter.ai/api/v1" + llm.CHAT_COMPLETIONS_PATH
    assert captured["headers"]["Authorization"] == "Bearer key-9"
    assert captured["timeout"] == llm.HTTP_TIMEOUT_SECONDS
    assert captured["body"]["model"] == "model-9"
    assert captured["body"]["messages"] == [{"role": "user", "content": "hi"}]
    assert captured["body"]["response_format"] == {"type": "json_object"}


def test_assistant_content_rejects_broken_envelopes():
    with pytest.raises(LLMResponseError):
        llm._assistant_content({"choices": []})
    with pytest.raises(LLMResponseError):
        llm._assistant_content({"choices": [{"message": {"content": 7}}]})
