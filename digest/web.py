import json
import re
import secrets
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from queue import Queue, Empty
from time import monotonic as clock
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from .accounts import AccountError, Accounts
from .ai import AIError, connect
from .chatgpt import ChatGPT
from .deliver import Bot, DeliveryError, TelegramError, send_email, send_verification_email
from .editor import Editor
from .pipeline import Digest, Section
from .scheduler import Scheduler, send_now
from .settings import Change, Topic, apply_change

PAGES = ("topics", "schedule", "ai", "delivery", "status", "setup")
ADMIN_PAGES = (*PAGES, "admin")
COMMON_TIMEZONES = (
    ("America/New_York", "Eastern (EST/EDT)"),
    ("America/Chicago", "Central (CST/CDT)"),
    ("America/Denver", "Mountain (MST/MDT)"),
    ("America/Los_Angeles", "Pacific (PST/PDT)"),
    ("Europe/London", "London (GMT/BST)"),
    ("Europe/Berlin", "Europe (CET/CEST)"),
    ("UTC", "UTC"),
)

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
        values = {}
        for k in ("username", "host", "port"):
            if k in form:
                values[k] = form[k]
        values["to"] = ", ".join(v.strip() for v in form.getlist("to") if v.strip())
    elif action == "set_ai":
        values = dict(kind=form["kind"], model=form["model"])
        if form["kind"] == "compatible":
            values["base_url"] = form["base_url"].strip()
            values["model"] = form.get("custom_model", "").strip() or form["model"]
            values["compatible_model"] = values["model"]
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


def _action(app, form, username, store, links):
    action = form["action"]
    if action == "create_invite":
        if username != "admin":
            raise ValueError()
        share_email = "share_email" in form
        share_ai = "share_ai" in form
        code = app.state.accounts.create_invite(form.get("note", ""),
                                                share_email=share_email, share_ai=share_ai)
        return f"Invite code created: {code}"
    if action == "revoke_invite":
        if username != "admin":
            raise ValueError()
        ok = app.state.accounts.revoke_invite(form["code"])
        return "Invite revoked." if ok else "Invite already used or not found."
    if action == "set_google":
        if username != "admin":
            raise ValueError()
        cid = form.get("google_client_id", "").strip()
        secret = form.get("google_client_secret", "").strip()
        if cid:
            store.set_secret("google_client_id", cid)
        if secret:
            store.set_secret("google_client_secret", secret)
        return "Google Sign-In settings saved."
    if action == "clear_google":
        if username != "admin":
            raise ValueError()
        store.set_secret("google_client_id", None)
        store.set_secret("google_client_secret", None)
        return "Google Sign-In disabled."
    if action == "create_ai_code":
        if username != "admin":
            raise ValueError()
        code = app.state.accounts.create_ai_code(form.get("note", ""))
        return f"Shared AI code created: {code}"
    if action == "revoke_ai_code":
        if username != "admin":
            raise ValueError()
        ok = app.state.accounts.revoke_ai_code(form["code"])
        return "AI code revoked." if ok else "AI code already used or not found."
    if action == "toggle_shared_ai":
        if username != "admin":
            raise ValueError()
        target_user = form["username"]
        enabled = form.get("enabled") == "1"
        ok = app.state.accounts.set_shared_ai(target_user, enabled)
        return f"Shared ChatGPT {'enabled' if enabled else 'disabled'} for {target_user}." if ok else "User not found."
    if action == "redeem_ai_code":
        app.state.accounts.redeem_ai_code(username, form.get("code", ""))
        return "Shared ChatGPT access enabled."
    if action == "use_shared_ai":
        if not app.state.accounts.has_shared_ai(username):
            raise ValueError()
        apply_change(store, Change("set_ai", None, {"kind": "chatgpt", "model": form.get("model", "")}))
        return "Switched to shared ChatGPT."
    if action == "share_topic":
        topic_name = form["target"].strip().casefold()
        topic = next((t for t in store.load().topics if t.name.casefold() == topic_name), None)
        if not topic:
            raise ValueError()
        app.state.accounts.share_topic(username, topic)
        return f"Shared topic: {topic.name}."
    if action == "import_topic":
        shared = app.state.accounts.get_shared_topic(int(form["shared_id"]))
        if not shared:
            raise ValueError()
        apply_change(store, Change("add_topic", None, {
            "name": shared["name"],
            "note": shared["note"],
            "subtopics": shared["subtopics"],
            "telegram": False,
        }))
        return f"Imported topic: {shared['name']}."
    if action == "hide_shared_topic":
        hidden = set(json.loads(store.get_secret("hidden_shared_topics") or "[]"))
        hidden.add(int(form["shared_id"]))
        store.set_secret("hidden_shared_topics", json.dumps(sorted(hidden)))
        return "Shared topic hidden."
    if action == "unhide_shared_topics":
        store.set_secret("hidden_shared_topics", "[]")
        return "Showing all shared topics."
    if action == "delete_shared_topic":
        ok = app.state.accounts.delete_shared_topic(int(form["shared_id"]), username)
        return "Removed shared topic." if ok else "Shared topic not found."
    if action == "delete_user":
        if username != "admin":
            raise ValueError()
        target_user = form["username"]
        ok = app.state.accounts.delete_user(target_user)
        if ok:
            for key, (_, _, owner) in list(app.state.sessions.items()):
                if owner == target_user:
                    app.state.sessions.pop(key, None)
            app.state.links_by_user.pop(target_user, None)
        return f"Deleted user {target_user}." if ok else "User not found."
    if action == "connect":
        if username != "admin":
            raise ValueError()
        return start_login(store)
    if action == "disconnect":
        if username != "admin":
            raise ValueError()
        ChatGPT(store).disconnect()
        return "Disconnected."
    if action == "test_ai":
        shared = app.state.store if app.state.accounts.has_shared_ai(username) else None
        if connect(store, shared_chatgpt_store=shared).complete("Respond exactly with OK.", "Test").strip() != "OK":
            raise AIError("invalid")
        return "AI replied OK."
    if action == "test_email":
        if username != "admin":
            today = datetime.now(UTC).date().isoformat()
            usage = json.loads(store.get_secret("test_email_usage") or "{}")
            count = usage.get("count", 0) if usage.get("day") == today else 0
            if count >= 2:
                return "Daily test email limit (2) reached. Try again tomorrow."
        sample = Section(Topic(id=0, name="Delivery test"), [])
        send_email(store, Digest("morning", datetime.now().date(), [sample], []),
                   sender_store=app.state.store)
        if username != "admin":
            today = datetime.now(UTC).date().isoformat()
            usage = json.loads(store.get_secret("test_email_usage") or "{}")
            count = (usage.get("count", 0) if usage.get("day") == today else 0) + 1
            store.set_secret("test_email_usage", json.dumps({"day": today, "count": count}))
        return "Test email sent."
    if action == "send":
        record = "record" in form
        shared = app.state.store if app.state.accounts.has_shared_ai(username) else None
        threading.Thread(target=send_now, args=(store, record, app.state.store, shared), daemon=True).start()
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
            code = links.issue(bot)
            return f"Send {code} to @{info['username']} in a private chat within 10 minutes, then choose Check link."
        if action == "check":
            return "Linked." if links.check(bot) else "Code not found. Check the chat and try again."
        chat = store.get_secret(bot + "_chat")
        if not chat:
            raise ValueError()
        Bot(store.get_secret(bot + "_token")).call("sendMessage", chat_id=chat, text="Daily Digest test")
        return "Test sent."
    if action == "password":
        if not form["password"].strip():
            raise ValueError()
        app.state.accounts.set_password(username, form["password"])
        for key, (_, _, owner) in list(app.state.sessions.items()):
            if owner == username:
                app.state.sessions.pop(key, None)
        return RedirectResponse("/login", 303)
    if action == "set_email" and username != "admin":
        apply_change(store, Change("set_email", None, {
            "to": ", ".join(v.strip() for v in form.getlist("to") if v.strip()),
        }), int(form["version"]))
        return "Saved."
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
        elif "host" in form and old.email.host != form["host"].strip():
            store.set_secret("email_password", None)
    return "Saved."


def create_app(store):
    accounts = Accounts(store)

    @asynccontextmanager
    async def lifespan(app):
        def _has_shared(target):
            return any(accounts.has_shared_ai(u) and s is target for u, s in accounts.all_stores())
        scheduler = Scheduler(store, stores=lambda: [s for _, s in accounts.all_stores()],
                              shared_ai=_has_shared)
        editor = Editor(store, stores=lambda: accounts.all_stores())
        scheduler.start()
        editor.start()
        yield
        editor.stop()
        scheduler.stop()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store = store
    app.state.accounts = accounts
    app.state.sessions = {}
    app.state.links = Links(store)
    app.state.links_by_user = {"admin": app.state.links}
    app.state.send_verification_email = send_verification_email
    app.state.email_code_log = []
    app.state.google_states = {}
    app.state.google_http = httpx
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

    def _google_redirect_uri(request: Request) -> str:
        proto = request.headers.get("x-forwarded-proto") or request.url.scheme
        host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
        return f"{proto}://{host}/auth/google/callback"

    @app.get("/auth/google")
    def google_start(request: Request):
        cid = store.get_secret("google_client_id")
        if not (cid and store.get_secret("google_client_secret")):
            return RedirectResponse("/login", 303)
        now_ts = clock()
        for k, exp in list(app.state.google_states.items()):
            if exp <= now_ts:
                app.state.google_states.pop(k, None)
        state = secrets.token_urlsafe(24)
        app.state.google_states[state] = now_ts + 600
        params = dict(
            client_id=cid,
            redirect_uri=_google_redirect_uri(request),
            response_type="code",
            scope="openid email profile",
            state=state,
            prompt="select_account",
        )
        response = RedirectResponse("https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params), 303)
        response.set_cookie("google_state", state, httponly=True, samesite="lax", max_age=600)
        return response

    @app.get("/auth/google/callback")
    def google_callback(request: Request, code: str = "", state: str = ""):
        expected = request.cookies.get("google_state", "")
        expires = app.state.google_states.pop(state, 0)
        if not code or not state or not expected or state != expected or clock() >= expires:
            return PlainTextResponse("Google sign-in expired or invalid. Please try again.", 400)
        cid = store.get_secret("google_client_id")
        secret = store.get_secret("google_client_secret")
        if not (cid and secret):
            return PlainTextResponse("Google sign-in is not configured.", 400)
        try:
            tok = app.state.google_http.post(
                "https://oauth2.googleapis.com/token",
                data=dict(code=code, client_id=cid, client_secret=secret,
                          redirect_uri=_google_redirect_uri(request),
                          grant_type="authorization_code"),
                timeout=15,
            )
            tok.raise_for_status()
            access = tok.json()["access_token"]
            info = app.state.google_http.get(
                "https://openidconnect.googleapis.com/v1/userinfo",
                headers={"Authorization": f"Bearer {access}"},
                timeout=15,
            )
            info.raise_for_status()
            payload = info.json()
            if not payload.get("email_verified"):
                return PlainTextResponse("Your Google email must be verified.", 400)
            email = payload["email"]
        except Exception:
            return PlainTextResponse("Google sign-in failed. Please try again.", 400)
        user = accounts.get_or_create_google_user(email)
        sid = secrets.token_urlsafe()
        app.state.sessions[sid] = (secrets.token_urlsafe(), clock() + 43200, user)
        response = RedirectResponse("/topics", 303)
        response.set_cookie("digest", sid, httponly=True, samesite="lax")
        response.delete_cookie("google_state")
        return response

    @app.get("/")
    def root():
        return RedirectResponse("/topics", 303)

    def user_links(username, user_store):
        if username not in app.state.links_by_user:
            app.state.links_by_user[username] = Links(user_store)
        return app.state.links_by_user[username]

    def handle(request, page, form):
        if page not in (*ADMIN_PAGES, "login", "logout", "register"):
            return PlainTextResponse("Not found", 404)
        sid = request.cookies.get("digest", "")
        sessions = app.state.sessions
        now = clock()
        for key, (_, expiry, _) in list(sessions.items()):
            if expiry <= now:
                sessions.pop(key, None)
        csrf, _, owner = sessions.get(sid, ("", 0, None))
        if owner is True:
            owner = "admin"
        elif owner is False:
            owner = None
        if owner and owner != "admin" and not accounts.get_user(owner):
            sessions.pop(sid, None)
            owner = None
        if not owner and page not in ("login", "register"):
            return RedirectResponse("/login", 303)
        if page == "admin" and owner != "admin":
            return PlainTextResponse("Forbidden", 403)
        if form is not None and (not csrf or csrf != form.get("csrf")):
            return PlainTextResponse("Invalid form. Reload the page.", 403)
        if not csrf:
            sid, csrf = secrets.token_urlsafe(), secrets.token_urlsafe()
            sessions[sid] = (csrf, now + 900, None)
        is_admin = owner == "admin"
        nav_pages = ADMIN_PAGES if is_admin else PAGES
        user_store = accounts.store_for(owner) if owner else store

        def render(message="", status=200, pending_email=""):
            has_shared_ai = bool(owner and accounts.has_shared_ai(owner))
            google_enabled = bool(store.get_secret("google_client_id") and store.get_secret("google_client_secret"))
            data = dict(page=page, pages=nav_pages, csrf=csrf, setup=bool(app.state.setup),
                        message=message, models={}, username=owner or "", is_admin=is_admin,
                        timezones=COMMON_TIMEZONES, sender_email=store.load().email.username,
                        has_shared_ai=has_shared_ai, pending_email=pending_email,
                        google_enabled=google_enabled)
            if owner and page in ADMIN_PAGES:
                flags = {k: bool(user_store.get_secret(k)) for k in ("chatgpt_session", "news_chat",
                         "editor_chat", "email_password", "ai_key", "news_token", "editor_token")}
                runs = sorted(user_store.runs().values(), key=lambda r: r["started"], reverse=True)
                settings = user_store.load()
                data.update(s=settings, flags=flags, runs=runs)
                if page == "topics":
                    hidden = set(json.loads(user_store.get_secret("hidden_shared_topics") or "[]"))
                    owned = {t.name.casefold() for t in settings.topics}
                    all_shared = app.state.accounts.list_shared_topics()
                    data["shared_topics"] = [
                        dict(st, imported=(st["name"].casefold() in owned))
                        for st in all_shared if st["id"] not in hidden
                    ]
                    data["hidden_shared_count"] = sum(1 for st in all_shared if st["id"] in hidden)
                if page == "ai":
                    providers = {}
                    if is_admin and flags["chatgpt_session"]:
                        providers["chatgpt"] = ChatGPT(user_store)
                    if settings.ai.kind == "compatible" and settings.ai.base_url:
                        providers["compatible"] = connect(user_store)
                    for kind, provider in providers.items():
                        try:
                            data["models"][kind] = provider.models()
                        except AIError:
                            data["models"][kind] = []
                if page == "admin":
                    users = []
                    for row in accounts.list_users():
                        u_store = accounts.store_for(row["username"])
                        u_runs = sorted(u_store.runs().values(), key=lambda r: r["started"], reverse=True)
                        users.append(dict(
                            username=row["username"],
                            topics=len(u_store.load().topics),
                            last_run=u_runs[0] if u_runs else None,
                            shared_ai=bool(row.get("shared_ai")),
                        ))
                    data.update(invites=accounts.list_invites(), ai_codes=accounts.list_ai_codes(), users=users)
            response = templates.TemplateResponse(request=request, name="page.html", context=data,
                                                  status_code=status)
            response.set_cookie("digest", sid, httponly=True, samesite="lax")
            return response

        if form is None:
            return render()
        if page == "register":
            with auth_lock:
                failures[:] = [stamp for stamp in failures if stamp > clock() - 60]
                if len(failures) >= 5:
                    return render("Please wait a minute before trying again.", 429)
                mode = form.get("mode", "invite")
                if mode == "send_code":
                    email = (form.get("email") or "").strip().lower()
                    now_ts = clock()
                    app.state.email_code_log[:] = [(t, e) for t, e in app.state.email_code_log if t > now_ts - 3600]
                    if len(app.state.email_code_log) >= 10 or sum(1 for _, e in app.state.email_code_log if e == email) >= 3:
                        return render("Too many verification emails sent. Please try again later.", 429)
                    try:
                        vcode = accounts.start_email_signup(email, form.get("password", ""))
                        app.state.send_verification_email(store, email, vcode)
                    except AccountError as exc:
                        failures.append(clock())
                        return render(str(exc), 400)
                    except DeliveryError:
                        return render("Could not send verification email. Contact the admin.", 400)
                    app.state.email_code_log.append((now_ts, email))
                    return render(f"We sent a 6-digit verification code to {email}.", pending_email=email)
                if mode == "verify":
                    email = (form.get("email") or "").strip().lower()
                    try:
                        new_user = accounts.verify_email_signup(email, form.get("code", ""))
                    except AccountError as exc:
                        failures.append(clock())
                        return render(str(exc), 400, pending_email=email)
                else:
                    try:
                        new_user = accounts.register(form.get("code", ""), form.get("username", ""),
                                                     form.get("password", ""))
                    except AccountError as exc:
                        failures.append(clock())
                        return render(str(exc), 400)
                failures.clear()
                sessions.pop(sid, None)
                sid = secrets.token_urlsafe()
                sessions[sid] = (secrets.token_urlsafe(), clock() + 43200, new_user)
                response = RedirectResponse("/topics", 303)
                response.set_cookie("digest", sid, httponly=True, samesite="lax")
                return response
        if page == "login":
            with auth_lock:
                failures[:] = [stamp for stamp in failures if stamp > clock() - 60]
                if len(failures) >= 5:
                    return render("Please wait a minute before trying again.", 429)
                password = form.get("password", "")
                entered_user = (form.get("username") or "admin").strip().lower()
                if app.state.setup:
                    ok = entered_user == "admin" and bool(password.strip()) and form.get("code") == app.state.setup
                    if ok:
                        store.set_secret("page_password", password)
                        app.state.setup = None
                else:
                    ok = accounts.verify(entered_user, password)
                if not ok:
                    failures.append(clock())
                    return render("Check your sign-in details.", 401)
                failures.clear()
                sessions.pop(sid, None)
                sid = secrets.token_urlsafe()
                sessions[sid] = (secrets.token_urlsafe(), clock() + 43200, entered_user)
                response = RedirectResponse("/topics", 303)
                response.set_cookie("digest", sid, httponly=True, samesite="lax")
                return response
        if page == "logout":
            sessions.pop(sid, None)
            return RedirectResponse("/login", 303)
        try:
            result = _action(app, form, owner, user_store, user_links(owner, user_store))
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
