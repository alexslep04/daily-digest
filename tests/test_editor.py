import json
from datetime import time

import pytest

from digest import settings
from digest.ai import AIError
from digest.deliver import TelegramError
from digest.editor import EDITOR_ACTIONS, Editor
from digest.settings import Change, apply_change
from digest.store import Store


class FakeBot:
    def __init__(self, fail_get_me=False):
        self.calls = []
        self.fail_get_me = fail_get_me

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == "getMe":
            if self.fail_get_me:
                raise TelegramError("bad token")
            return {"username": "testbot"}
        return {"ok": True}

    def sent(self):
        return [p for m, p in self.calls if m == "sendMessage"]

    def last_buttons(self):
        return self.sent()[-1]["reply_markup"]["inline_keyboard"][0]


class FakeAI:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def complete(self, instructions, data):
        self.calls.append((instructions, data))
        if isinstance(self.response, Exception):
            raise self.response
        return json.dumps(self.response)


def make_editor(tmp_path, ai=None, bot=None, smtp_tester=None):
    store = Store(tmp_path)
    store.set_secret("editor_chat", "123")
    store.set_secret("editor_token", "111:oldtoken")
    bot = bot or FakeBot()
    now = [100.0]
    editor = Editor(
        store,
        ai_factory=lambda s: ai or FakeAI({"reply": "What topic?", "changes": [], "special": None}),
        bot=bot,
        clock=lambda: now[0],
        bot_factory=lambda tok: FakeBot(fail_get_me=(tok == "222:bad")),
        smtp_tester=smtp_tester or (lambda s, pw: None),
    )
    return store, bot, editor, now


def msg(text, chat_id="123", msg_id=1, chat_type="private"):
    return {"message": {"message_id": msg_id, "text": text, "chat": {"id": chat_id, "type": chat_type}}}


def tap(data, chat_id="123"):
    return {"callback_query": {"id": "cb1", "data": data, "message": {"chat": {"id": chat_id, "type": "private"}}}}


def test_every_action_reachable():
    assert set(EDITOR_ACTIONS) == set(settings.ACTIONS)


def test_strangers_ignored(tmp_path):
    store, bot, editor, _ = make_editor(tmp_path)
    editor.handle(msg("/topics", chat_id="999"))
    editor.handle(tap("confirm:abc", chat_id="999"))
    assert bot.calls == []


def test_nothing_changes_before_confirm(tmp_path):
    ai = FakeAI({"reply": "", "changes": [{"action": "set_schedule", "target": None, "values": {"morning": "08:30"}}], "special": None})
    store, bot, editor, _ = make_editor(tmp_path, ai=ai)
    editor.handle(msg("move the morning digest to 8:30"))
    assert store.load().morning == time(7)
    confirm = bot.last_buttons()[0]["callback_data"]
    editor.handle(tap(confirm))
    assert store.load().morning == time(8, 30)


def test_confirm_twice_applies_once(tmp_path):
    ai = FakeAI({"reply": "", "changes": [{"action": "add_topic", "target": None, "values": {"name": "NBA", "note": "Scores"}}], "special": None})
    store, bot, editor, _ = make_editor(tmp_path, ai=ai)
    editor.handle(msg("add NBA"))
    confirm = bot.last_buttons()[0]["callback_data"]
    editor.handle(tap(confirm))
    editor.handle(tap(confirm))
    assert len(store.load().topics) == 1
    assert "already handled or expired" in bot.sent()[-1]["text"]


def test_confirm_after_setting_changed_is_refused(tmp_path):
    ai = FakeAI({"reply": "", "changes": [{"action": "set_schedule", "target": None, "values": {"morning": "08:30"}}], "special": None})
    store, bot, editor, _ = make_editor(tmp_path, ai=ai)
    editor.handle(msg("move morning to 8:30"))
    confirm = bot.last_buttons()[0]["callback_data"]
    apply_change(store, Change("set_schedule", None, {"morning": "09:00"}))
    editor.handle(tap(confirm))
    assert store.load().morning == time(9)
    assert "changed since that request" in bot.sent()[-1]["text"]


def test_commands_work_when_ai_is_down(tmp_path):
    store, bot, editor, _ = make_editor(tmp_path, ai=FakeAI(AIError("unavailable")))
    apply_change(store, Change("add_topic", None, {"name": "AI", "note": "Models"}))
    editor.handle(msg("/topics"))
    assert "AI" in bot.sent()[-1]["text"]
    editor.handle(msg("/pause AI"))
    editor.handle(tap(bot.last_buttons()[0]["callback_data"]))
    assert store.load().topics[0].paused is True
    editor.handle(msg("/resume AI"))
    editor.handle(tap(bot.last_buttons()[0]["callback_data"]))
    assert store.load().topics[0].paused is False
    editor.handle(msg("/times 08:15 21:00"))
    editor.handle(tap(bot.last_buttons()[0]["callback_data"]))
    assert store.load().morning == time(8, 15)


def test_secret_skips_ai_is_deleted_and_not_repeated(tmp_path):
    ai = FakeAI({"reply": "unused", "changes": [], "special": None})
    store, bot, editor, _ = make_editor(tmp_path, ai=ai)
    editor.handle(msg("/secret"))
    editor.handle(tap("secret:ai_key"))
    secret_val = "sk-super-secret-value"
    editor.handle(msg(secret_val, msg_id=42))
    assert ai.calls == []
    assert any(m == "deleteMessage" and p["message_id"] == 42 for m, p in bot.calls)
    assert all(secret_val not in p["text"] for p in bot.sent())
    assert store.get_secret("ai_key") == secret_val


def test_bad_new_token_keeps_old_one(tmp_path):
    store, bot, editor, _ = make_editor(tmp_path)
    store.set_secret("news_token", "333:good")
    editor.handle(msg("/secret"))
    editor.handle(tap("secret:news_token"))
    editor.handle(msg("222:bad", msg_id=7))
    assert store.get_secret("news_token") == "333:good"
    assert "rejected" in bot.sent()[-1]["text"]


def test_unclear_request_asks_instead_of_guessing(tmp_path):
    ai = FakeAI({"reply": "Which topic should I pause?", "changes": [], "special": None})
    store, bot, editor, _ = make_editor(tmp_path, ai=ai)
    editor.handle(msg("pause it"))
    assert bot.sent()[-1]["text"] == "Which topic should I pause?"
    assert "reply_markup" not in bot.sent()[-1]
