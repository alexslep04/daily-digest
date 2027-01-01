import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Protocol

import httpx
from pydantic import BaseModel, ValidationError

from .settings import AIConfig
from .store import Store


class AIError(Exception):
    def __init__(self, kind: str, retry_at: datetime | None = None):
        self.kind = kind
        self.retry_at = retry_at
        super().__init__(kind)


class AI(Protocol):
    def complete(self, instructions: str, data: str) -> str: ...


def ask_json[T: BaseModel](ai: AI, instructions: str, data: dict, model: type[T]) -> T:
    prompt = instructions + "\nReturn only JSON matching " + json.dumps(model.model_json_schema())
    for _ in range(2):
        answer = ai.complete(prompt, json.dumps(data, ensure_ascii=False))
        try:
            return model.model_validate_json(answer)
        except ValidationError:
            prompt += "\nThe previous answer failed validation. Check the schema."
    raise AIError("invalid")


@contextmanager
def api_errors():
    try:
        yield
    except (httpx.TimeoutException, httpx.RemoteProtocolError):
        raise AIError("timeout") from None
    except httpx.HTTPError:
        raise AIError("unavailable") from None
    except (ValueError, IndexError, KeyError, TypeError, AttributeError):
        raise AIError("invalid") from None


def check(response: httpx.Response):
    if response.status_code == 429:
        delay = response.headers.get("Retry-After", "")
        try:
            reset = (datetime.now(UTC) + timedelta(seconds=int(delay))
                     if delay.isdigit() else parsedate_to_datetime(delay))
        except (ValueError, TypeError, OverflowError):
            reset = None
        raise AIError("limit", reset)
    if response.status_code in (401, 403):
        raise AIError("disconnected")
    response.raise_for_status()
    return response


class Compatible:
    def __init__(self, config: AIConfig, key=None, client=None):
        self.config = config
        self.key = key
        self.client = client or httpx.Client(timeout=120)

    def models(self) -> list[str]:
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        with api_errors():
            response = self.client.get(self.config.base_url.rstrip("/") + "/models",
                                       headers=headers, timeout=8)
            return [row["id"] for row in check(response).json()["data"] if row.get("id")]

    def complete(self, instructions: str, data: str) -> str:
        if not self.config.base_url or not self.config.model:
            raise AIError("disconnected")
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        messages = [{"role": "system", "content": instructions}, {"role": "user", "content": data}]
        with api_errors():
            response = self.client.post(self.config.base_url.rstrip("/") + "/chat/completions",
                                        headers=headers, json=dict(model=self.config.model, messages=messages))
            text = check(response).json()["choices"][0]["message"]["content"]
            if not isinstance(text, str) or not text.strip():
                raise AIError("invalid")
            return text


class FallbackAI:
    def __init__(self, primary, secondary):
        self.primary = primary
        self.secondary = secondary

    def models(self) -> list[str]:
        return self.primary.models()

    def complete(self, instructions: str, data: str) -> str:
        try:
            return self.primary.complete(instructions, data)
        except AIError as exc:
            if exc.kind in ("limit", "disconnected", "unavailable"):
                return self.secondary.complete(instructions, data)
            raise


def connect(store: Store, shared_chatgpt_store: Store | None = None) -> AI:
    from .chatgpt import ChatGPT

    config = store.load().ai
    if config.kind == "compatible":
        return Compatible(config, store.get_secret("ai_key"))
    primary = ChatGPT(shared_chatgpt_store if shared_chatgpt_store is not None else store)
    fallback_model = config.compatible_model or ""
    if config.fallback and config.base_url and fallback_model:
        secondary = Compatible(
            AIConfig(kind="compatible", base_url=config.base_url, model=fallback_model),
            store.get_secret("ai_key"),
        )
        return FallbackAI(primary, secondary)
    return primary
