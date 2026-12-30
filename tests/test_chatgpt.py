import json
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from digest.ai import AIError
from digest.chatgpt import ChatGPT, CALLBACK
from digest.store import Store


@pytest.fixture
def service(tmp_path):
    store = Store(tmp_path)
    session = dict(client_id="issued", access_token="fake", refresh_token="old",
                   scope="chatgpt.tokens.use.direct", expires_at=time.time() + 3600)
    store.set_secret("chatgpt_session", json.dumps(session))
    replies = {
        "/.well-known/openid-configuration": httpx.Response(200, json={
            "issuer": "https://auth.openai.com",
            "authorization_endpoint": "https://auth.openai.com/authorize",
            "token_endpoint": "https://auth.openai.com/token",
            "jwks_uri": "https://auth.openai.com/keys",
        }),
        "/v1/models": httpx.Response(200, json={"models": [{"slug": "test", "visibility": "list"}]}),
    }
    calls = []

    def handle(request):
        calls.append(request)
        return replies[request.url.path]

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        yield ChatGPT(store, client), replies, calls


def test_wrong_state_rejected(service):
    ai, replies, calls = service
    ai.store.set_secret("chatgpt_session", None)
    ai.login_url()
    with pytest.raises(AIError):
        ai.finish(CALLBACK + "?state=wrong&code=test&client_id=issued")
    assert ai.store.get_secret("chatgpt_session") is None
    assert len(calls) == 1


@pytest.mark.parametrize("valid", [True, False])
def test_signed_login_checks_nonce(service, valid):
    ai, replies, calls = service
    ai.store.set_secret("chatgpt_session", None)
    query = parse_qs(urlsplit(ai.login_url()).query)
    assert query["client_id"] == ["dynamic_agent_client"]
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    replies["/keys"] = httpx.Response(200, json={"keys": [dict(jwk, kid="test")]})
    claims = dict(iss="https://auth.openai.com", aud="issued", sub="subject",
                  exp=int(time.time()) + 300, nonce=query["nonce"][0] if valid else "wrong")
    token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test"})
    replies["/token"] = httpx.Response(200, json=dict(id_token=token, access_token="fake",
        refresh_token="old", expires_in=3600, scope="chatgpt.tokens.use.direct"))
    callback = CALLBACK + "?code=test&client_id=issued&state=" + query["state"][0]
    if valid:
        ai.finish(callback)
        assert json.loads(ai.store.get_secret("chatgpt_session"))["client_id"] == "issued"
    else:
        with pytest.raises(AIError):
            ai.finish(callback)
        assert ai.store.get_secret("chatgpt_session") is None


@pytest.mark.parametrize("done", [True, False])
def test_stream_requires_completion(service, done):
    ai, replies, calls = service
    stream = 'data: {"type":"response.output_text.delta","delta":"OK"}\n\n'
    if done:
        stream += 'data: {"type":"response.completed"}\n\n'
    replies["/v1/responses"] = httpx.Response(200, text=stream)
    if done:
        assert ai.complete("x", "y") == "OK"
    else:
        with pytest.raises(AIError) as e:
            ai.complete("x", "y")
        assert e.value.kind == "timeout"
    body = json.loads(calls[-1].content)
    assert body["stream"] and not body["store"]
    assert not {"temperature", "max_output_tokens"} & body.keys()


def test_two_threads_refresh_once(service):
    ai, replies, calls = service
    s = json.loads(ai.store.get_secret("chatgpt_session"))
    ai.store.set_secret("chatgpt_session", json.dumps(dict(s, expires_at=0)))
    replies["/token"] = httpx.Response(200, json=dict(access_token="new", refresh_token="rotated",
                                                     expires_in=3600))
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda _: ai.models(), range(2))) == [["test"], ["test"]]
    assert sum(c.url.path == "/token" for c in calls) == 1
    assert json.loads(ai.store.get_secret("chatgpt_session"))["refresh_token"] == "rotated"


def test_429_reports_limit_and_reset_time(service):
    ai, replies, calls = service
    replies["/v1/responses"] = httpx.Response(429, headers={"Retry-After": "60"})
    with pytest.raises(AIError) as e:
        ai.complete("x", "y")
    assert e.value.kind == "limit"
    assert 55 < e.value.retry_at.timestamp() - time.time() <= 60


def test_exact_model_is_used_without_default_lookup(service):
    ai, replies, calls = service
    settings = ai.store.load()
    settings.ai.model = "second-v2"
    ai.store.save(settings)
    replies["/v1/responses"] = httpx.Response(200, text=
        'data: {"type":"response.output_text.delta","delta":"OK"}\n\n'
        'data: {"type":"response.completed"}\n\n')
    assert ai.complete("x", "y") == "OK"
    assert len(calls) == 1 and json.loads(calls[0].content)["model"] == "second-v2"
