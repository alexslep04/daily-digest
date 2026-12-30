"""Direct plan access per https://developers.openai.com/siwc/token-sharing-open-source/sign-in."""
import base64
import hashlib
import json
import secrets
import threading
import time
import uuid
from datetime import UTC, datetime
from functools import cached_property
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import jwt

from .ai import AIError, api_errors, check
from .store import Store

AUTH = "https://auth.openai.com"
API = "https://api.openai.com/v1"
CALLBACK = "http://127.0.0.1:1455/auth/callback"
DIRECT = "chatgpt.tokens.use.direct"
REGISTER = "dynamic_agent_client"
_session_lock = threading.Lock()


class ChatGPT:
    def __init__(self, store: Store, client=None):
        self.store = store
        self.client = client or httpx.Client(timeout=120)
        self.pending = None

    @cached_property
    def endpoints(self):
        discovery = check(self.client.get(AUTH + "/.well-known/openid-configuration")).json()
        if discovery["issuer"] != AUTH:
            raise AIError("invalid")
        return discovery

    def _session(self):
        return json.loads(self.store.get_secret("chatgpt_session") or "{}")

    def login_url(self) -> str:
        with api_errors(), _session_lock:
            host = self.store.get_secret("chatgpt_host")
            if not host:
                host = uuid.uuid4().urn
                self.store.set_secret("chatgpt_host", host)
            registration = self._session() or json.loads(
                self.store.get_secret("chatgpt_registration") or "{}")
            state, nonce, verifier = [secrets.token_urlsafe(48) for _ in range(3)]
            self.pending = (state, nonce, verifier, registration, time.monotonic())
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            params = dict(client_id=registration.get("client_id", REGISTER),
                          ext_agent_host_id=host, response_type="code", redirect_uri=CALLBACK,
                          scope=f"openid profile email offline_access resource.invoke {DIRECT}",
                          resource=API, state=state, nonce=nonce, code_challenge_method="S256",
                          code_challenge=challenge.decode().rstrip("="))
            if not registration:
                params["agent_name_hint"] = "Daily Digest"
            return self.endpoints["authorization_endpoint"] + "?" + urlencode(params)

    def _tokens(self, client_id, **form):
        r = self.client.post(self.endpoints["token_endpoint"],
                             data=dict(form, client_id=client_id, resource=API))
        if r.status_code == 400:
            raise AIError("disconnected")
        tokens = check(r).json()
        if not tokens["refresh_token"] or not tokens["access_token"]:
            raise AIError("invalid")
        return dict(access_token=tokens["access_token"], refresh_token=tokens["refresh_token"],
                    expires_at=time.time() + int(tokens["expires_in"]),
                    **{k: tokens[k] for k in ("id_token", "scope") if k in tokens})

    def _identity(self, token, client_id, nonce):
        keys = check(self.client.get(self.endpoints["jwks_uri"])).json()
        try:
            kid = jwt.get_unverified_header(token)["kid"]
            key = jwt.PyJWKSet.from_dict(keys)[kid]
            claims = jwt.decode(token, key.key, algorithms=["RS256", "ES256"],
                                issuer=AUTH, audience=client_id,
                                options={"require": ["exp", "sub", "nonce"]})
        except jwt.PyJWTError:
            raise AIError("invalid") from None
        if claims["nonce"] != nonce:
            raise AIError("invalid")
        return claims["sub"]

    def finish(self, callback_url: str):
        with api_errors(), _session_lock:
            if not self.pending or callback_url.partition("?")[0] != CALLBACK:
                raise AIError("invalid")
            state, nonce, verifier, registration, started = self.pending
            self.pending = None
            query = parse_qs(urlsplit(callback_url).query)
            if query.get("state") != [state] or time.monotonic() - started > 600:
                raise AIError("invalid")
            if "error" in query:
                raise AIError("disconnected")
            client_id = query.get("client_id", [registration.get("client_id")])[0]
            if not client_id or client_id == REGISTER or registration.get("client_id", client_id) != client_id:
                raise AIError("invalid")
            tokens = self._tokens(client_id, grant_type="authorization_code", code=query["code"][0],
                                  code_verifier=verifier, redirect_uri=CALLBACK)
            subject = self._identity(tokens["id_token"], client_id, nonce)
            if registration.get("subject", subject) != subject:
                raise AIError("invalid")
            if DIRECT not in tokens.get("scope", "").split():
                raise AIError("disconnected")
            identity = dict(subject=subject, client_id=client_id)
            self.store.set_secret("chatgpt_session", json.dumps(dict(tokens, **identity)))
            self.store.set_secret("chatgpt_registration", json.dumps(identity))

    def _headers(self):
        with _session_lock:
            session = self._session()
            if not session:
                raise AIError("disconnected")
            if session["expires_at"] <= time.time() + 60:
                session.update(self._tokens(session["client_id"], grant_type="refresh_token",
                                            refresh_token=session["refresh_token"]))
                self.store.set_secret("chatgpt_session", json.dumps(session))
            if DIRECT not in session["scope"].split():
                raise AIError("disconnected")
            return {"Authorization": "Bearer " + session["access_token"]}

    def disconnect(self):
        with api_errors(), _session_lock:
            session = self._session()
            if session:
                check(self.client.post(self.endpoints["revocation_endpoint"], data={
                    "client_id": session["client_id"], "token": session["refresh_token"],
                    "token_type_hint": "refresh_token"}))
                self.store.set_secret("chatgpt_session", None)
            self.pending = None

    def models(self) -> list[str]:
        with api_errors():
            r = check(self.client.get(API + "/models", headers=self._headers()))
            return [m["slug"] for m in r.json()["models"] if m.get("visibility") == "list"]

    def complete(self, instructions: str, data: str) -> str:
        with api_errors():
            model = self.store.load().ai.model or self.models()[0]
            body = dict(model=model, instructions=instructions, store=False, stream=True,
                        input=[{"role": "user", "content": data}])
            with self.client.stream("POST", API + "/responses", headers=self._headers(), json=body) as r:
                check(r)
                return _reply(r.iter_lines())


def _reply(lines):
    parts = []
    for line in lines:
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        event = json.loads(payload)
        kind = event["type"]
        if kind == "response.output_text.delta":
            parts.append(event["delta"])
        elif kind == "response.completed":
            text = "".join(parts)
            if not text.strip():
                raise AIError("invalid")
            return text
        elif kind in {"response.failed", "response.incomplete", "error"}:
            error = event.get("response", event).get("error") or event
            if "limit" in error.get("code", ""):
                reset = error.get("resets_at")
                raise AIError("limit", datetime.fromtimestamp(reset, UTC) if reset else None)
            raise AIError("unavailable")
    raise AIError("timeout")
