from datetime import UTC, datetime
from pathlib import Path

import pytest
from digest import sources
from digest.settings import Topic, Source


@pytest.fixture
def net(monkeypatch):
    calls = []

    def download(url):
        calls.append(url)
        if "news.google.com" in url:
            return Path("tests/data/search.xml").read_bytes()
        if "arena.example" in url:
            return b"<rss><channel><title>Arena</title><item><title>Local team wins</title><link>https://arena.example/story</link></item></channel></rss>"
        raise sources.FetchError()
    monkeypatch.setattr(sources, "get", download)
    return calls


def test_only_found_outlets_and_search_always_runs(net):
    topic = Topic(id=1, name="Basketball", sources=[Source(name="Arena", feed_url="https://arena.example/rss")])
    items, errors = sources.collect(topic, datetime.now(UTC))
    assert {i.outlet for i in items} == {"Arena", "Field"}
    assert all(i.url == "https://arena.example/story" for i in items if i.outlet == "Arena")
    assert any("bing.com" in u for u in net) and errors


def test_blocked_source_never_returns(net):
    topic = Topic(id=1, name="Basketball", sources=[
        Source(name="Arena", feed_url="https://arena.example/rss", blocked=True)])
    items, _ = sources.collect(topic, datetime.now(UTC))
    assert [i.outlet for i in items] == ["Field"]
    assert sources.refresh_sources(topic, items) == topic.sources


def test_empty_homepage(monkeypatch):
    monkeypatch.setattr(sources, "get", lambda url: b"")
    assert sources.discover_feed("https://empty.example") is None


def test_followup_uses_only_matching_publisher_link():
    item = sources.Item("Town approves transit plan", "https://news.google.com/abc", "Daily",
                        "https://daily.example", None, "")
    page = b"""<a href="https://other.example/article">Town approves transit plan</a>
        <a href="/unrelated">Other event</a>
        <a href="/report">Town approves transit plan</a>"""
    assert sources._direct(item, lambda url: page).url == "https://daily.example/report"
    assert sources._direct(item, lambda url: b"<p>No match</p>") is None


def test_followup_search_is_short(monkeypatch):
    def capture(topic, start, download):
        assert topic.phrases == ["City council transit vote"]
        return [], []
    monkeypatch.setattr(sources, "collect", capture)
    sources.expand(Topic(id=1, name="Test"), "City council transit vote Tuesday 2026", None, None, [])
