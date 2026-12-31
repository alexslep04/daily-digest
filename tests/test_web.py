import re
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from digest import web
from digest.store import Store


@pytest.fixture
def app(tmp_path):
    store = Store(tmp_path)
    return web.create_app(store)


def csrf(client, path="/login"):
    return re.search('name="csrf" value="([^"]+)"', client.get(path).text)[1]


def login(app):
    client = TestClient(app)
    r = client.post("/login", data=dict(csrf=csrf(client), code=app.state.setup, password="test-password"))
    assert r.status_code == 200 and "Overall interest" in r.text
    return client


def test_pages_protected(app):
    client = TestClient(app)
    for name in ("topics", "schedule", "delivery", "ai", "status"):
        assert client.get("/" + name).url.path == "/login"
    assert client.post("/login", data={"password":"test"}).status_code == 403
    r = client.post("/login", data=dict(csrf=csrf(client), password="test-password", code="wrong"))
    assert r.status_code == 401


def test_lockout(app, monkeypatch):
    client = TestClient(app)
    token = csrf(client)
    for i in range(5):
        client.post("/login", data=dict(csrf=token, password="wrong"))
    assert client.post("/login", data=dict(csrf=token, password="wrong")).status_code == 429


def test_change_and_csrf(app):
    client = login(app)
    assert client.post("/topics", data={"action":"add_topic"}).status_code == 403
    token = csrf(client, "/topics")
    r = client.post("/topics", data=dict(csrf=token, version=0, action="add_topic", name="<Test>",
        note="Interest", subtopics=["One", "Two"], morning="on", email="on"))
    assert "&lt;Test&gt;" in r.text
    assert 'value="One"' in r.text and 'value="Two"' in r.text
    assert "Add subtopic" in r.text
    assert len(app.state.store.load().topics[0].subtopics) == 2
    client.post("/schedule", data=dict(csrf=token, version=1, action="set_schedule",
        morning="08:30", night="21:00", timezone="UTC"))
    assert app.state.store.load().morning.hour == 8
    r = client.post("/delivery", data=dict(csrf=token, version=2, action="set_email",
        host="smtp.gmail.com", port="587", username="sender@example.com",
        to=["one@example.com", "two@example.com"]))
    assert app.state.store.load().email.to == "one@example.com, two@example.com"
    assert 'value="one@example.com"' in r.text and 'value="two@example.com"' in r.text


def test_secrets_not_rendered(app):
    client = login(app)
    for key in ("news_token", "editor_token", "email_password", "ai_key"):
        app.state.store.set_secret(key, "private-example")
    for page in ("topics", "schedule", "delivery", "status", "ai"):
        assert "private-example" not in client.get("/"+page).text


def test_link_once_and_expires(app, monkeypatch):
    clock = Mock(return_value=0)
    monkeypatch.setattr(web, "clock", clock)
    links = app.state.links
    code = links.issue("news")
    assert not links.accept("editor", code, 1)
    assert links.accept("news", code, 1)
    assert not links.accept("news", code, 2)
    assert app.state.store.get_secret("news_chat") == "1"
    code = links.issue("editor")
    clock.return_value = 601
    assert not links.accept("editor", code, 2)


def test_bot_forms(app, monkeypatch):
    client = login(app)
    token = csrf(client, "/delivery")
    api = Mock()
    monkeypatch.setattr(web, "Bot", lambda key: api)
    api.call.return_value = {"username": "testbot"}
    form = dict(csrf=token, bot="news", action="issue", token="123:dummy")
    r = client.post("/delivery", data=form)
    code = re.search("Send ([a-f0-9]+) to", r.text)[1]
    api.call.return_value = [
        dict(update_id=1, message=dict(text=code, chat=dict(type="group", id=9))),
        dict(update_id=2, message=dict(text=code, chat=dict(type="private", id=7)))]
    assert "Linked." in client.post("/delivery", data=dict(form, action="check")).text
    assert app.state.store.get_secret("news_chat") == "7"
    assert "dummy" not in r.text


@pytest.mark.parametrize("status,expected", [(401, "rejected"), (429, "rate limit"),
                                             (503, "unavailable"), (0, "timed out")])
def test_link_failure_is_specific_and_private(app, monkeypatch, status, expected):
    import httpx
    client = login(app)
    def respond(url, **kwargs):
        if not status:
            raise httpx.ReadTimeout(url)
        return httpx.Response(status, request=httpx.Request("POST", url), text=url)
    monkeypatch.setattr(httpx, "post", respond)
    secret = "123:synthetic"
    r = client.post("/delivery", data=dict(csrf=csrf(client, "/delivery"), action="issue",
                                          bot="news", token=secret))
    assert expected in r.text and secret not in r.text
    assert app.state.store.get_secret("news_token") is None


def test_link_paste_cleanup(app, monkeypatch):
    client = login(app)
    api = Mock()
    api.return_value.call.return_value = {"username": "example"}
    monkeypatch.setattr(web, "Bot", api)
    r = client.post("/delivery", data=dict(csrf=csrf(client, "/delivery"), action="issue",
                                          bot="editor", token=" \u200b123:synthetic\ufeff "))
    api.assert_called_once_with("123:synthetic")
    assert "synthetic" not in r.text


def test_model_picker_loads_and_remembers_exact_id(app, monkeypatch):
    client = login(app)
    store = app.state.store
    store.set_secret("chatgpt_session", "test-session")
    monkeypatch.setattr(web.ChatGPT, "models", lambda self: ["first", "second-v2"])
    page = client.get("/ai")
    assert '<select name="model"' in page.text
    assert 'value="second-v2"' in page.text
    client.post("/ai", data=dict(csrf=csrf(client, "/ai"), version=0, action="set_ai",
                                 kind="chatgpt", model="second-v2"))
    assert store.load().ai.model == "second-v2"
    assert 'value="second-v2" selected' in client.get("/ai").text
    monkeypatch.setattr(web.ChatGPT, "models", Mock(side_effect=web.AIError("timeout")))
    fallback = client.get("/ai").text
    assert "Could not load" in fallback and 'value="second-v2" selected' in fallback


def test_compatible_picker_and_manual_entry(app, monkeypatch):
    client = login(app)
    monkeypatch.setattr(web, "connect", lambda store: Mock(models=lambda: ["provider/model"]))
    client.post("/ai", data=dict(csrf=csrf(client, "/ai"), version=0, action="set_ai",
                                 kind="compatible", base_url="https://example.org/v1",
                                 model="", custom_model="manual-id"))
    assert app.state.store.load().ai.model == "manual-id"
    assert 'value="provider/model"' in client.get("/ai").text
