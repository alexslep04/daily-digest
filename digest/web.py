import re
import secrets
import threading
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from queue import Queue, Empty
from time import monotonic as clock

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from .ai import AIError, connect
from .chatgpt import ChatGPT
from .deliver import Bot, DeliveryError, TelegramError, send_email
from .editor import Editor
from .pipeline import Digest, Section
from .scheduler import Scheduler, send_now
from .settings import Change, Topic, apply_change

PAGES = ("topics", "schedule", "ai", "delivery", "status")
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


def link_code(bot):
    if bot not in ("news", "editor"):
        raise ValueError()
    return secrets.token_hex(6)


class Links:
    def __init__(self, store):
        self.store = store
        self.pending = {}
        self.lock = threading.Lock()

    def issue(self, bot):
        code = link_code(bot)
        with self.lock:
            self.pending[bot] = (code, clock() + 600)
        return code

    def accept(self, bot, code, chat):
        with self.lock:
            expected, expires = self.pending.get(bot, ("", 0))
            if clock() >= expires or not expected or code != expected:
                return False
            self.store.set_secret(bot + "_chat", str(chat))
            del self.pending[bot]
            return True

    def check(self, bot):
        api = Bot(self.store.get_secret(bot + "_token"))
        offset = int(self.store.get_secret(bot + "_offset") or 0)
        for update in api.call("getUpdates", offset=offset, timeout=0):
            message = update.get("message", {})
            chat = message.get("chat", {})
            self.store.set_secret(bot + "_offset", str(update["update_id"] + 1))
            if chat.get("type") == "private" and self.accept(bot, message.get("text", "").strip(), chat["id"]):
                return True
        return False


def start_login(store):
    from .__main__ import login
    ready = Queue()

    def listen():
        try:
            login(store, ready.put)
        except (AIError, OSError):
            ready.put(None)

    threading.Thread(target=listen, daemon=True).start()
    try:
        url = ready.get(timeout=30)
    except Empty:
        url = None
    if not url:
        raise AIError("unavailable")
    return RedirectResponse(url, 303)


def _change(form):
    action = form["action"]
    target = form.get("target")
    fields = {"set_schedule": ("morning", "night", "timezone"),
              "add_source": ("name", "feed_url"),
              "block_source": ("feed_url",), "remove_source": ("feed_url",),
              "delete_topic": ()}
    if action == "set_email":
        values = {k: form[k] for k in ("username", "host", "port")}
        values["to"] = ", ".join(v.strip() for v in form.getlist("to") if v.strip())
    elif action == "set_ai":
        values = dict(kind=form["kind"], model=form["model"])
        if form["kind"] == "compatible":
            values["base_url"] = form["base_url"].strip()
            values["model"] = form.get("custom_model", "").strip() or form["model"]
            if not values["base_url"] or not values["model"]:
                raise ValueError()
    elif action in ("add_topic", "edit_topic"):
        values = dict(name=form["name"], note=form["note"],
                      subtopics=[line.strip() for item in form.getlist("subtopics")
                                 for line in item.splitlines() if line.strip()])
        for key in ("morning", "night", "email", "telegram", "paused"):
            values[key] = key in form
    else:
        values = {k: form[k] for k in fields[action]}
    return Change(action, target, values)


def _action(app, form):
    store = app.state.store
    action = form["action"]
    if action == "connect":
        return start_login(store)
    if action == "disconnect":
        ChatGPT(store).disconnect()
        return "Disconnected."
    if action == "test_ai":
        if connect(store).complete("Respond exactly with OK.", "Test").strip() != "OK":
            raise AIError("invalid")
        return "AI replied OK."
    if action == "test_email":
        sample = Section(Topic(id=0, name="Delivery test"), [])
        send_email(store, Digest("morning", datetime.now().date(), [sample], []))
        return "Test email sent."
    if action == "send":
        threading.Thread(target=send_now, args=(store,), daemon=True).start()
        return "Digest requested. Refresh to see progress."
    if action in ("issue", "check", "test_bot"):
        bot = form["bot"]
        if bot not in ("news", "editor"):
            raise ValueError()
        if action == "issue":
            pasted = re.sub(r"[\s\u200b-\u200f\ufeff]", "", form.get("token", ""))
            token = pasted or store.get_secret(bot + "_token")
            if not token:
                raise TelegramError("Enter this bot's token from BotFather first.")
            if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
                raise TelegramError("The token format looks incomplete. Paste only the bot ID, colon and secret from BotFather, without a URL or quotes.")
            info = Bot(token).call("getMe")
            other = "editor" if bot == "news" else "news"
            if token == store.get_secret(other + "_token"):
                raise TelegramError("This token belongs to the other bot. Use a different token for each bot.")
            if token != store.get_secret(bot + "_token"):
                for suffix in ("_offset", "_chat"):
                    store.set_secret(bot + suffix, None)
                store.set_secret(bot + "_token", token)
            code = app.state.links.issue(bot)
            return f"Send {code} to @{info['username']} in a private chat within 10 minutes, then choose Check link."
        if action == "check":
            return "Linked." if app.state.links.check(bot) else "Code not found. Check the chat and try again."
        chat = store.get_secret(bot + "_chat")
        if not chat:
            raise ValueError()
        Bot(store.get_secret(bot + "_token")).call("sendMessage", chat_id=chat, text="Daily Digest test")
        return "Test sent."
    if action == "password":
        if not form["password"].strip():
            raise ValueError()
        store.set_secret("page_password", form["password"])
        app.state.sessions.clear()
        return RedirectResponse("/login", 303)
    change = _change(form)
    old = store.load()
    apply_change(store, change, int(form["version"]))
    if action == "set_ai" and form["kind"] == "compatible":
        if form.get("ai_key"):
            store.set_secret("ai_key", form["ai_key"])
        elif old.ai.base_url != form["base_url"].strip():
            store.set_secret("ai_key", None)
    if action == "set_email":
        if form.get("email_password"):
            store.set_secret("email_password", form["email_password"])
        elif old.email.host != form["host"].strip():
            store.set_secret("email_password", None)
    return "Saved."


def create_app(store):
    @asynccontextmanager
    async def lifespan(app):
        scheduler = Scheduler(store)
        editor = Editor(store)
        scheduler.start()
        editor.start()
        yield
        editor.stop()
        scheduler.stop()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store = store
    app.state.sessions = {}
    app.state.links = Links(store)
    app.state.setup = None if store.get_secret("page_password") else secrets.token_urlsafe(12)
    if app.state.setup:
        print("Daily Digest setup code:", app.state.setup, flush=True)
    failures = []
    auth_lock = threading.Lock()

    @app.middleware("http")
    async def headers(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'self' https://auth.openai.com"
        return response

    @app.get("/")
    def root():
        return RedirectResponse("/topics", 303)

    def handle(request, page, form):
        if page not in (*PAGES, "login", "logout"):
            return PlainTextResponse("Not found", 404)
        sid = request.cookies.get("digest", "")
        sessions = app.state.sessions
        now = clock()
        for key, (_, expiry, _) in list(sessions.items()):
            if expiry <= now:
                sessions.pop(key, None)
        csrf, _, owner = sessions.get(sid, ("", 0, False))
        if not owner and page != "login":
            return RedirectResponse("/login", 303)
        if form is not None and (not csrf or csrf != form.get("csrf")):
            return PlainTextResponse("Invalid form. Reload the page.", 403)
        if not csrf:
            sid, csrf = secrets.token_urlsafe(), secrets.token_urlsafe()
            sessions[sid] = (csrf, now + 900, False)

        def render(message="", status=200):
            data = dict(page=page, pages=PAGES, csrf=csrf, setup=bool(app.state.setup),
                        message=message, models={})
            if owner and page in PAGES:
                flags = {k: bool(store.get_secret(k)) for k in ("chatgpt_session", "news_chat",
                         "editor_chat", "email_password", "ai_key", "news_token", "editor_token")}
                runs = sorted(store.runs().values(), key=lambda r: r["started"], reverse=True)
                settings = store.load()
                data.update(s=settings, flags=flags, runs=runs)
                if page == "ai":
                    providers = {}
                    if flags["chatgpt_session"]:
                        providers["chatgpt"] = ChatGPT(store)
                    if settings.ai.kind == "compatible" and settings.ai.base_url:
                        providers["compatible"] = connect(store)
                    for kind, provider in providers.items():
                        try:
                            data["models"][kind] = provider.models()
                        except AIError:
                            data["models"][kind] = []
            response = templates.TemplateResponse(request=request, name="page.html", context=data,
                                                  status_code=status)
            response.set_cookie("digest", sid, httponly=True, samesite="lax")
            return response

        if form is None:
            return render()
        if page == "login":
            with auth_lock:
                failures[:] = [stamp for stamp in failures if stamp > clock() - 60]
                if len(failures) >= 5:
                    return render("Please wait a minute before trying again.", 429)
                password = form.get("password", "")
                if app.state.setup:
                    ok = bool(password.strip()) and form.get("code") == app.state.setup
                    if ok:
                        store.set_secret("page_password", password)
                        app.state.setup = None
                else:
                    ok = store.verify_password(password)
                if not ok:
                    failures.append(clock())
                    return render("Check your sign-in details.", 401)
                failures.clear()
                sessions.pop(sid, None)
                sid = secrets.token_urlsafe()
                sessions[sid] = (secrets.token_urlsafe(), clock() + 43200, True)
                response = RedirectResponse("/topics", 303)
                response.set_cookie("digest", sid, httponly=True, samesite="lax")
                return response
        if page == "logout":
            sessions.pop(sid, None)
            return RedirectResponse("/login", 303)
        try:
            result = _action(app, form)
        except TelegramError as exc:
            return render(exc.reason, 400)
        except (AIError, DeliveryError):
            return render("Connection failed. Check the saved settings and try again.", 400)
        except (ValueError, KeyError):
            return render("Could not save. Check the fields and reload if settings changed.", 400)
        if isinstance(result, RedirectResponse):
            return result
        return render(result)

    @app.api_route("/{page}", methods=["GET", "POST"])
    async def page_view(request: Request, page: str):
        form = await request.form() if request.method == "POST" else None
        return await run_in_threadpool(handle, request, page, form)

    return app
