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

    # Alice cannot access /admin or ChatGPT connect
    assert alice.get("/admin").status_code == 403
    ai_page = alice.get("/ai").text
    assert "only available to the admin" in ai_page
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
