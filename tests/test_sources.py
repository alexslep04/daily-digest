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
