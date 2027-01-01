import json
from unittest.mock import Mock

import httpx
import pytest
from pydantic import BaseModel

from digest.ai import AIError, Compatible, FallbackAI, ask_json, connect
from digest.settings import AIConfig, Change, apply_change
from digest.store import Store


class Pick(BaseModel):
    number: int


def test_ask_json_retries_once_then_fails():
    ai = Mock()
    ai.complete.side_effect = ["nonsense", "{}"]
    with pytest.raises(AIError) as e:
        ask_json(ai, "x", {}, Pick)
    assert e.value.kind == "invalid" and ai.complete.call_count == 2


@pytest.mark.parametrize("key", [None, "dummy"])
def test_compatible_posts_to_chat_completions(key):
    def handle(request):
        assert request.url == "https://example.org/v1/chat/completions"
        assert ("authorization" in request.headers) == bool(key)
        assert json.loads(request.content)["messages"][1]["content"] == "data"
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    config = AIConfig(kind="compatible", base_url="https://example.org/v1/", model="test")
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        assert Compatible(config, key, client).complete("instructions", "data") == "OK"


def test_fallback_ai_only_falls_back_on_limit_or_outage():
    primary = Mock()
    secondary = Mock()
    secondary.complete.return_value = "from-secondary"
    primary.complete.side_effect = AIError("limit")
    assert FallbackAI(primary, secondary).complete("i", "d") == "from-secondary"

    primary.complete.side_effect = AIError("invalid")
    with pytest.raises(AIError) as exc:
        FallbackAI(primary, secondary).complete("i", "d")
    assert exc.value.kind == "invalid"


def test_connect_uses_fallback_when_compatible_configured(tmp_path):
    store = Store(tmp_path)
    apply_change(store, Change("set_ai", None, {"kind": "chatgpt", "model": "gpt-6.2-sol"}))
    assert not isinstance(connect(store), FallbackAI)

    apply_change(store, Change("set_ai", None, {
        "kind": "chatgpt", "model": "gpt-6.2-sol",
        "base_url": "https://openrouter.ai/api/v1", "compatible_model": "openai/gpt-4o-mini",
    }))
    assert isinstance(connect(store), FallbackAI)
