import json
from unittest.mock import Mock

import httpx
import pytest
from pydantic import BaseModel

from digest.ai import AIError, Compatible, ask_json
from digest.settings import AIConfig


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
