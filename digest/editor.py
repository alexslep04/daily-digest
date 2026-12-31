import logging
import re
import secrets
import smtplib
import ssl
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from .ai import AIError, ask_json, connect
from .chatgpt import ChatGPT
from .deliver import Bot, DeliveryError, TelegramError, send_email
from .pipeline import Digest, Section
from .scheduler import send_now
from .settings import ACTIONS, Change, InvalidChange, StaleChange, Topic, apply_change, describe

EDITOR_ACTIONS = set(ACTIONS)
SPECIAL_ACTIONS = {"send_now", "test_ai", "test_email", "test_news", "test_editor",
                   "disconnect_chatgpt", "status"}
SECRETS = {
    "email_password": "Gmail app password",
    "ai_key": "AI API key",
    "news_token": "News bot token",
    "editor_token": "Editor bot token",
    "page_password": "Web page password",
}
TTL = 600
_TOKEN_RE = re.compile(r"[0-9]+:[A-Za-z0-9_-]+")


class ProposedChange(BaseModel):
    action: str
    target: str | None = None
    values: dict = {}


class Plan(BaseModel):
    reply: str = ""
    changes: list[ProposedChange] = []
    special: str | None = None


def _norm_time(value: str) -> str:
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", value.strip())
    if not match:
        raise ValueError("Invalid time")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("Invalid time")
    return f"{hour:02d}:{minute:02d}"


def _test_smtp(store, password: str):
    config = store.load().email
    if not config.username:
        return
    with smtplib.SMTP(config.host, config.port, timeout=15) as server:
        server.starttls(context=ssl.create_default_context())
        server.login(config.username, password)


class Editor:
    def __init__(self, store, ai_factory=connect, bot=None, clock=time.monotonic,
                 bot_factory=Bot, smtp_tester=_test_smtp, stores=None):
        self.store = store
        self.ai_factory = ai_factory
        self._fixed_bot = bot
        self.clock = clock
        self.bot_factory = bot_factory
        self.smtp_tester = smtp_tester
        self.stores = stores
        self._children = {}
        self.pending = {}
        self.awaiting_secret = None
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def _bot(self):
        if self._fixed_bot is not None:
            return self._fixed_bot
        token = self.store.get_secret("editor_token")
        return self.bot_factory(token) if token else None

    def _send(self, chat, text, buttons=None):
        bot = self._bot()
        if not bot:
            return
        params = dict(chat_id=chat, text=text)
        if buttons:
            params["reply_markup"] = {"inline_keyboard": buttons}
        try:
            bot.call("sendMessage", **params)
        except DeliveryError:
            pass

    def _answer_callback(self, callback_id, text=""):
        bot = self._bot()
        if not bot:
            return
        try:
            bot.call("answerCallbackQuery", callback_query_id=callback_id, text=text)
        except DeliveryError:
            pass

    def _delete(self, chat, message_id):
        bot = self._bot()
        if not bot or message_id is None:
            return
        try:
            bot.call("deleteMessage", chat_id=chat, message_id=message_id)
        except DeliveryError:
            pass

    def _prune(self):
        now = self.clock()
        for key, (_, _, expires) in list(self.pending.items()):
            if now >= expires:
                self.pending.pop(key, None)
        if self.awaiting_secret and now >= self.awaiting_secret[1]:
            self.awaiting_secret = None

    def _propose(self, chat, changes: list[Change]):
        settings = self.store.load()
        lines = []
        try:
            for change in changes:
                if change.action not in EDITOR_ACTIONS:
                    raise InvalidChange("Unknown change")
                lines.append("• " + describe(settings, change))
        except InvalidChange as exc:
            self._send(chat, f"Can't make that change: {exc}")
            return
        token = secrets.token_hex(6)
        with self.lock:
            self.pending[token] = (changes, settings.version, self.clock() + TTL)
        buttons = [[{"text": "Confirm", "callback_data": f"confirm:{token}"},
                    {"text": "Cancel", "callback_data": f"cancel:{token}"}]]
        self._send(chat, "Apply this change?\n" + "\n".join(lines), buttons)

    def _propose_special(self, chat, special: str):
        label = special.replace("_", " ").capitalize()
        token = secrets.token_hex(6)
        with self.lock:
            self.pending[token] = (special, self.store.load().version, self.clock() + TTL)
        buttons = [[{"text": "Confirm", "callback_data": f"confirm:{token}"},
                    {"text": "Cancel", "callback_data": f"cancel:{token}"}]]
        self._send(chat, f"Run: {label}?", buttons)

    def _run_special(self, chat, special: str):
        if special == "status":
            self._send(chat, self._status_text())
        elif special == "send_now":
            threading.Thread(target=send_now, args=(self.store,), daemon=True).start()
            self._send(chat, "Digest requested.")
        elif special == "disconnect_chatgpt":
            ChatGPT(self.store).disconnect()
            self._send(chat, "Disconnected from ChatGPT.")
        elif special == "test_ai":
            try:
                ok = self.ai_factory(self.store).complete("Respond exactly with OK.", "Test").strip() == "OK"
            except AIError:
                ok = False
            self._send(chat, "AI replied OK." if ok else "AI test failed.")
        elif special == "test_email":
            sample = Section(Topic(id=0, name="Delivery test"), [])
            try:
                send_email(self.store, Digest("morning", datetime.now().date(), [sample], []))
            except DeliveryError:
                self._send(chat, "Email test failed. Check your email settings.")
            else:
                self._send(chat, "Test email sent.")
        elif special in ("test_news", "test_editor"):
            which = "news" if special == "test_news" else "editor"
            token = self.store.get_secret(which + "_token")
            target_chat = self.store.get_secret(which + "_chat")
            if not token or not target_chat:
                self._send(chat, f"{which.title()} bot is not linked.")
                return
            try:
                self.bot_factory(token).call("sendMessage", chat_id=target_chat, text="Daily Digest test")
            except DeliveryError:
                self._send(chat, f"{which.title()} bot test failed.")
            else:
                self._send(chat, f"{which.title()} bot test sent.")

    def _status_text(self) -> str:
        runs = sorted(self.store.runs().values(), key=lambda r: r.get("started", 0), reverse=True)[:5]
        if not runs:
            return "No runs yet."
        lines = []
        for r in runs:
            state = r.get("error") or ("Skipped" if r.get("skipped") else ("Done" if r.get("finished") else "Running"))
            lines.append(f"• {r.get('day')} {r.get('name', '').title()}: {state}")
        return "Recent runs:\n" + "\n".join(lines)

    def _topics_text(self) -> str:
        topics = self.store.load().topics
        if not topics:
            return "No topics configured."
        lines = []
        for t in topics:
            state = "paused" if t.paused else "active"
            subs = f" ({', '.join(sub.name for sub in t.subtopics)})" if t.subtopics else ""
            lines.append(f"• {t.name}{subs} — {state}")
        return "Topics:\n" + "\n".join(lines)

    def _handle_secret_value(self, chat, message_id, raw_text: str):
        name, _ = self.awaiting_secret
        self.awaiting_secret = None
        self._delete(chat, message_id)
        value = raw_text.strip()
        if not value:
            self._send(chat, "Cancelled: empty value. Existing secret kept.")
            return
        if name in ("news_token", "editor_token"):
            cleaned = re.sub(r"[\s\u200b-\u200f\ufeff]", "", value)
            if not _TOKEN_RE.fullmatch(cleaned):
                self._send(chat, "That token looks incomplete. Keeping the existing token.")
                return
            other = "editor_token" if name == "news_token" else "news_token"
            if cleaned == self.store.get_secret(other):
                self._send(chat, "That token belongs to the other bot. Keeping the existing token.")
                return
            try:
                self.bot_factory(cleaned).call("getMe")
            except (DeliveryError, TelegramError):
                self._send(chat, "Telegram rejected that token. Keeping the existing token.")
                return
            if cleaned != self.store.get_secret(name):
                prefix = name.removesuffix("_token")
                self.store.set_secret(prefix + "_offset", None)
                self.store.set_secret(name, cleaned)
            self._send(chat, f"{SECRETS[name]} updated.")
            return
        if name == "email_password":
            cleaned = value.replace(" ", "")
            try:
                self.smtp_tester(self.store, cleaned)
            except (OSError, ValueError, RuntimeError, smtplib.SMTPException):
                self._send(chat, "Email login failed with that password. Keeping the existing password.")
                return
            self.store.set_secret(name, cleaned)
            self._send(chat, "Gmail app password updated.")
            return
        self.store.set_secret(name, value)
        self._send(chat, f"{SECRETS[name]} updated.")

    def _handle_command(self, chat, text: str) -> bool:
        parts = text.split()
        cmd = parts[0].split("@")[0].lower()
        arg = text[len(parts[0]):].strip()
        if cmd in ("/start", "/help"):
            self._send(chat, (
                "Commands:\n"
                "/topics — list topics\n"
                "/pause <name> — pause a topic\n"
                "/resume <name> — resume a topic\n"
                "/times [HH:MM HH:MM] — view or change schedule\n"
                "/ai [chatgpt|local] — view or switch AI\n"
                "/status — recent runs\n"
                "/secret — update a password, key, or token\n\n"
                "Or just text me what you want to change."
            ))
        elif cmd == "/topics":
            self._send(chat, self._topics_text())
        elif cmd == "/status":
            self._send(chat, self._status_text())
        elif cmd == "/pause":
            if not arg:
                self._send(chat, "Usage: /pause <topic name>")
            else:
                self._propose(chat, [Change("edit_topic", arg, {"paused": True})])
        elif cmd == "/resume":
            if not arg:
                self._send(chat, "Usage: /resume <topic name>")
            else:
                self._propose(chat, [Change("edit_topic", arg, {"paused": False})])
        elif cmd == "/times":
            s = self.store.load()
            if not arg:
                zone = ZoneInfo(s.timezone)
                self._send(chat, f"Morning: {s.morning.strftime('%H:%M')}\nNight: {s.night.strftime('%H:%M')}\nTimezone: {zone.key}")
            elif len(parts) == 3:
                try:
                    self._propose(chat, [Change("set_schedule", None, {
                        "morning": _norm_time(parts[1]), "night": _norm_time(parts[2])})])
                except ValueError:
                    self._send(chat, "Usage: /times 08:30 20:00")
            else:
                self._send(chat, "Usage: /times 08:30 20:00")
        elif cmd == "/ai":
            s = self.store.load()
            if not arg:
                self._send(chat, f"AI: {s.ai.kind}\nModel: {s.ai.model or '(default)'}\nBase URL: {s.ai.base_url or '(none)'}")
            elif arg.lower() in ("local", "compatible"):
                self._propose(chat, [Change("set_ai", None, {"kind": "compatible"})])
            elif arg.lower() == "chatgpt":
                self._propose(chat, [Change("set_ai", None, {"kind": "chatgpt"})])
            else:
                self._send(chat, "Usage: /ai [chatgpt|local]")
        elif cmd == "/secret":
            buttons = [[{"text": label, "callback_data": f"secret:{key}"}] for key, label in SECRETS.items()]
            self._send(chat, "Which secret do you want to update?", buttons)
        else:
            return False
        return True

    def _handle_natural(self, chat, text: str):
        settings = self.store.load()
        instructions = (
            "You translate the owner's request into Daily Digest settings changes or a special action.\n"
            f"Valid change actions: {sorted(EDITOR_ACTIONS)}.\n"
            f"Valid special actions: {sorted(SPECIAL_ACTIONS)}.\n"
            "If the request is unclear or missing required details (like a topic name or interest), "
            "leave changes empty and special null, and ask a short clarifying question in reply.\n"
            "For ChatGPT sign-in, explain that it must be done from the web settings page.\n"
            "For passwords, keys, or tokens, tell the owner to send /secret."
        )
        data = {
            "request": text,
            "current_settings": settings.model_dump(mode="json"),
        }
        try:
            plan = ask_json(self.ai_factory(self.store), instructions, data, Plan)
        except AIError as exc:
            self._send(chat, f"AI unavailable ({exc.kind}). Try /topics, /pause, /resume, /times, /ai, /status, or /secret.")
            return
        if plan.changes:
            self._propose(chat, [Change(c.action, c.target, c.values) for c in plan.changes])
        elif plan.special in SPECIAL_ACTIONS:
            if plan.special == "status":
                self._send(chat, self._status_text())
            else:
                self._propose_special(chat, plan.special)
        else:
            self._send(chat, plan.reply or "Could you clarify what you'd like to change?")

    def _handle_callback(self, callback: dict):
        expected = self.store.get_secret("editor_chat")
        msg = callback.get("message") or {}
        chat = msg.get("chat") or {}
        if not expected or str(chat.get("id")) != str(expected):
            return
        data = callback.get("data", "")
        self._answer_callback(callback.get("id", ""))
        self._prune()
        if data.startswith("secret:"):
            key = data.split(":", 1)[1]
            if key not in SECRETS:
                return
            self.awaiting_secret = (key, self.clock() + TTL)
            self._send(chat["id"], f"Send the new {SECRETS[key]}. It will be deleted right away and never sent to the AI.")
            return
        if data.startswith("cancel:"):
            token = data.split(":", 1)[1]
            with self.lock:
                removed = self.pending.pop(token, None)
            self._send(chat["id"], "Cancelled." if removed else "That change was already handled or expired.")
            return
        if data.startswith("confirm:"):
            token = data.split(":", 1)[1]
            with self.lock:
                item = self.pending.pop(token, None)
            if not item:
                self._send(chat["id"], "That change was already handled or expired.")
                return
            payload, version, _ = item
            if isinstance(payload, str):
                self._run_special(chat["id"], payload)
                return
            try:
                current = self.store.load()
                if current.version != version:
                    raise StaleChange("Settings changed. Review the latest values first.")
                for change in payload:
                    current = apply_change(self.store, change, current.version)
            except StaleChange:
                self._send(chat["id"], "Settings changed since that request. Please ask again.")
            except InvalidChange as exc:
                self._send(chat["id"], f"Could not apply change: {exc}")
            else:
                self._send(chat["id"], "Saved.")

    def handle(self, update: dict):
        if "callback_query" in update:
            self._handle_callback(update["callback_query"])
            return
        expected = self.store.get_secret("editor_chat")
        msg = update.get("message") or {}
        chat = msg.get("chat") or {}
        if not expected or chat.get("type") != "private" or str(chat.get("id")) != str(expected):
            return
        text = (msg.get("text") or "").strip()
        if not text:
            return
        self._prune()
        if self.awaiting_secret:
            self._handle_secret_value(chat["id"], msg.get("message_id"), text)
            return
        if text.startswith("/") and self._handle_command(chat["id"], text):
            return
        self._handle_natural(chat["id"], text)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread.is_alive():
            self.thread.join(timeout=5)

    def _loop(self):
        while not self.stop_event.is_set():
            pairs = self.stores() if self.stores else [("admin", self.store)]
            active = []
            for name, target in pairs:
                if target.get_secret("editor_token") and target.get_secret("editor_chat"):
                    active.append((name, target))
            if not active:
                self.stop_event.wait(5)
                continue
            poll_timeout = 20 if len(active) == 1 else 2
            for name, target in active:
                if self.stop_event.is_set():
                    break
                if name == "admin" and target is self.store:
                    worker = self
                else:
                    worker = self._children.get(name)
                    if worker is None or worker.store is not target:
                        worker = Editor(target, ai_factory=self.ai_factory, clock=self.clock,
                                        bot_factory=self.bot_factory, smtp_tester=self.smtp_tester)
                        self._children[name] = worker
                try:
                    bot = worker._bot()
                    offset = int(target.get_secret("editor_offset") or 0)
                    updates = bot.call("getUpdates", offset=offset, timeout=poll_timeout,
                                       allowed_updates=["message", "callback_query"])
                    for update in updates:
                        target.set_secret("editor_offset", str(update["update_id"] + 1))
                        worker.handle(update)
                except Exception as exc:
                    logging.error("Editor failed (%s)", type(exc).__name__)
                    self.stop_event.wait(2)
