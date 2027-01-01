import pytest
from fastapi.testclient import TestClient

from digest.accounts import AccountError, Accounts
from digest.settings import Change, apply_change
from digest.store import Store
from digest.web import create_app


def _csrf(client, path="/login"):
    text = client.get(path).text
    return text.split('name="csrf" value="', 1)[1].split('"', 1)[0]


def _setup_admin(tmp_path):
    store = Store(tmp_path)
    store.set_secret("page_password", "admin-pass")
    apply_change(store, Change("set_email", None, {
        "host": "smtp.gmail.com", "port": 587, "username": "sender@gmail.com", "to": "admin@gmail.com",
    }))
    store.set_secret("email_password", "abcdefghijklmnop")
    app = create_app(store)
    return store, app


def test_invite_register_and_isolation(tmp_path):
    store, app = _setup_admin(tmp_path)
    admin = TestClient(app)
    token = _csrf(admin)
    r = admin.post("/login", data=dict(csrf=token, username="admin", password="admin-pass"))
    assert r.url.path == "/topics"

    admin_token = _csrf(admin, "/admin")
    r = admin.post("/admin", data=dict(csrf=admin_token, action="create_invite", note="Alice", share_email="on"))
    assert "Invite code created: " in r.text
    code = r.text.split("Invite code created: ", 1)[1].split("<", 1)[0].strip()

    # Alice registers with the one-time code
    alice = TestClient(app)
    reg_token = _csrf(alice, "/register")
    r = alice.post("/register", data=dict(csrf=reg_token, code=code, username="alice", password="alice-pass"))
    assert r.url.path == "/topics"

    # Invite code cannot be reused
    bob = TestClient(app)
    bob_token = _csrf(bob, "/register")
    r = bob.post("/register", data=dict(csrf=bob_token, code=code, username="bob", password="bob-pass"))
    assert r.status_code == 400
    assert "Invalid or already-used" in r.text

    # Alice's store is isolated and inherited shared email sender (without admin's recipient)
    alice_store = app.state.accounts.store_for("alice")
    assert alice_store.load().email.username == "sender@gmail.com"
    assert alice_store.load().email.to == ""
    assert alice_store.get_secret("email_password") == "abcdefghijklmnop"
    apply_change(alice_store, Change("add_topic", None, {"name": "Alice Topic", "note": "Cats"}))
    assert store.load().topics == []

    # Alice cannot access /admin or admin ChatGPT session without a shared AI code
    assert alice.get("/admin").status_code == 403
    ai_page = alice.get("/ai").text
    assert "shared AI access code" in ai_page
    assert "Continue with ChatGPT" not in ai_page

    # Admin can delete Alice, invalidating her session and login
    r = admin.post("/admin", data=dict(csrf=admin_token, action="delete_user", username="alice"))
    assert "Deleted user alice." in r.text
    assert alice.get("/topics").url.path == "/login"
    assert app.state.accounts.verify("alice", "alice-pass") is False


def test_invite_without_shared_email_and_revoke(tmp_path):
    store = Store(tmp_path)
    store.set_secret("page_password", "admin-pass")
    store.set_secret("email_password", "abcdefghijklmnop")
    accounts = Accounts(store)

    code = accounts.create_invite("Bob", share_email=False)
    assert accounts.revoke_invite(code) is True
    with pytest.raises(AccountError):
        accounts.register(code, "bob", "bob-pass")

    code2 = accounts.create_invite("Carol", share_email=False)
    accounts.register(code2, "carol", "carol-pass")
    assert accounts.store_for("carol").get_secret("email_password") is None

    apply_change(store, Change("set_ai", None, {
        "kind": "compatible", "base_url": "https://openrouter.ai/api/v1", "model": "openai/gpt-4o-mini",
    }))
    store.set_secret("ai_key", "sk-shared-test")
    code3 = accounts.create_invite("Dave", share_ai=True)
    accounts.register(code3, "dave", "dave-pass")
    dave_store = accounts.store_for("dave")
    assert dave_store.load().ai.base_url == "https://openrouter.ai/api/v1"
    assert dave_store.load().ai.model == "openai/gpt-4o-mini"
    assert dave_store.get_secret("ai_key") == "sk-shared-test"


def test_shared_ai_code_and_toggle(tmp_path):
    store = Store(tmp_path)
    store.set_secret("page_password", "admin-pass")
    accounts = Accounts(store)
    inv = accounts.create_invite("Eve")
    accounts.register(inv, "eve", "eve-pass")
    assert accounts.has_shared_ai("eve") is False

    ai_code = accounts.create_ai_code("Eve")
    accounts.redeem_ai_code("eve", ai_code)
    assert accounts.has_shared_ai("eve") is True
    with pytest.raises(AccountError):
        accounts.redeem_ai_code("eve", ai_code)

    accounts.set_shared_ai("eve", False)
    assert accounts.has_shared_ai("eve") is False


def test_shared_topics_and_email_verification(tmp_path, monkeypatch):
    store, app = _setup_admin(tmp_path)
    sent_codes = []
    app.state.send_verification_email = lambda s, to, code: sent_codes.append((to, code))

    guest = TestClient(app)
    token = _csrf(guest, "/register")
    r = guest.post("/register", data=dict(csrf=token, mode="send_code", email="newbie@example.com", password="pw!@#"))
    assert r.status_code == 200
    assert len(sent_codes) == 1 and sent_codes[0][0] == "newbie@example.com"
    code = sent_codes[0][1]

    r = guest.post("/register", data=dict(csrf=token, mode="verify", email="newbie@example.com", code="000000"))
    assert r.status_code == 400
    r = guest.post("/register", data=dict(csrf=token, mode="verify", email="newbie@example.com", code=code))
    assert r.url.path == "/topics"

    newbie_store = app.state.accounts.store_for("newbie@example.com")
    assert newbie_store.load().email.to == "newbie@example.com"

    # Admin shares a topic; newbie imports it
    apply_change(store, Change("add_topic", None, {"name": "Tech", "note": "Chips", "subtopics": ["NVIDIA"]}))
    admin = TestClient(app)
    at = _csrf(admin, "/login")
    admin.post("/login", data=dict(csrf=at, username="admin", password="admin-pass"))
    at2 = _csrf(admin, "/topics")
    admin.post("/topics", data=dict(csrf=at2, action="share_topic", target="Tech"))

    shared = app.state.accounts.list_shared_topics()
    assert len(shared) == 1 and shared[0]["name"] == "Tech"
    nt = _csrf(guest, "/topics")
    guest.post("/topics", data=dict(csrf=nt, action="import_topic", shared_id=shared[0]["id"]))
    assert [t.name for t in newbie_store.load().topics] == ["Tech"]
    assert newbie_store.load().topics[0].telegram is False


def test_test_email_daily_limit_for_non_admin(tmp_path, monkeypatch):
    import digest.web as web_mod
    sent = []
    monkeypatch.setattr(web_mod, "send_email", lambda *args, **kwargs: sent.append(1))
    store, app = _setup_admin(tmp_path)
    inv = app.state.accounts.create_invite("Frank")
    app.state.accounts.register(inv, "frank", "frank-pass")

    frank = TestClient(app)
    ft = _csrf(frank, "/login")
    frank.post("/login", data=dict(csrf=ft, username="frank", password="frank-pass"))
    dt = _csrf(frank, "/delivery")
    assert "Test email sent." in frank.post("/delivery", data=dict(csrf=dt, action="test_email")).text
    assert "Test email sent." in frank.post("/delivery", data=dict(csrf=dt, action="test_email")).text
    assert "Daily test email limit (2) reached" in frank.post("/delivery", data=dict(csrf=dt, action="test_email")).text
    assert len(sent) == 2


def test_google_signin_creates_user_and_links_email(tmp_path):
    store, app = _setup_admin(tmp_path)
    store.set_secret("google_client_id", "cid-123")
    store.set_secret("google_client_secret", "secret-456")

    class FakeResp:
        def __init__(self, data):
            self._data = data
        def raise_for_status(self):
            pass
        def json(self):
            return self._data

    class FakeHttp:
        def post(self, url, **kwargs):
            return FakeResp({"access_token": "tok-abc"})
        def get(self, url, **kwargs):
            return FakeResp({"email": "guser@gmail.com", "email_verified": True})

    app.state.google_http = FakeHttp()
    client = TestClient(app)
    assert "Continue with Google" in client.get("/login").text
    assert "Sign up with Google" in client.get("/register").text

    start = client.get("/auth/google", follow_redirects=False)
    assert start.status_code == 303
    assert "accounts.google.com/o/oauth2/v2/auth" in start.headers["location"]
    state = start.headers["location"].split("state=", 1)[1].split("&", 1)[0]

    done = client.get(f"/auth/google/callback?code=abc&state={state}", follow_redirects=False)
    assert done.status_code == 303 and done.headers["location"] == "/topics"
    g_store = app.state.accounts.store_for("guser@gmail.com")
    assert g_store.load().email.to == "guser@gmail.com"
