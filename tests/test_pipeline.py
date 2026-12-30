import json
from datetime import UTC, datetime, timedelta

import pytest

from digest import pipeline as p
from digest.settings import Topic
from digest.sources import Item
from digest.store import Store

NOW = datetime(2026, 1, 1, tzinfo=UTC)


class Fake:
    update = False

    def complete(self, instructions, data):
        self.last = json.loads(data)
        if "items" in self.last:
            return json.dumps({"events": [{"items": [999]}] + [
                {"items": [i], "update": self.update} for i in self.last["items"]]})
        return json.dumps(dict(headline=self.last["sources"][0]["title"], brief="Brief", detail="Detail"))


@pytest.fixture
def case(tmp_path, monkeypatch):
    store = Store(tmp_path)
    s = store.load()
    s.topics = [Topic(id=1, name="First", phrases=["test"])]
    store.save(s)
    items = [Item("Opening", "https://example.org/story", "Daily", "", NOW, "")]
    monkeypatch.setattr(p, "gather", lambda *args: (items, []))
    monkeypatch.setattr(p, "article_text", lambda url: None)
    return store, Fake(), items


def run(case):
    return p.build(*case[:2], "morning", NOW)


def test_quiet_topic(case):
    case[2].clear()
    assert run(case).sections[0].events == []


def test_limit_and_unknown_numbers(case):
    for i in range(8):
        case[2].append(Item(str(i), f"https://example.org/{i}", str(i), "", NOW, ""))
    events = run(case).sections[0].events
    assert len(events) == 5
    assert all(e.sources[0] in case[2] for e in events)


def test_first_topic_keeps_story(case):
    s = case[0].load()
    s.topics.append(Topic(id=2, name="Second", phrases=["test"]))
    case[0].save(s)
    assert [len(section.events) for section in run(case).sections] == [1, 0]


def test_undated_item_considered_once(case):
    case[2][0].published = None
    d = run(case)
    assert d.sections[0].events
    case[0].remember(d)
    assert not run(case).sections[0].events


def test_repeat_and_update(case):
    case[0].remember(run(case))
    assert not run(case).sections[0].events
    case[1].update = True
    assert run(case).sections[0].events[0].update


def test_headline_only(case):
    run(case)
    assert case[1].last["sources"][0]["text"] is None


def test_balance():
    items = [Item(str(i), str(i), str(i % 4 if i < 100 else 0), "", NOW, "") for i in range(200)]
    kept = p.trim(items)
    assert len(kept) == 80
    assert sum(i.outlet == "0" for i in kept) <= 27


def test_lookback(case):
    store = case[0]
    assert p.since(store, 1, NOW) == NOW - timedelta(days=1)
    store.remember(run(case))
    assert p.since(store, 1, NOW + timedelta(hours=3)) == NOW
    assert p.since(store, 1, NOW + timedelta(days=5)) == NOW + timedelta(days=2)
