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
                {"items": [n for n, row in self.last["items"].items() if row["title"].split()[0] == key],
                 "update": self.update, "query": key}
                for key in dict.fromkeys(row["title"].split()[0] for row in self.last["items"].values())]})
        if "candidates" in self.last:
            return json.dumps({"verified": list(self.last["candidates"])})
        return json.dumps(dict(headline=self.last["sources"][0]["title"], brief="Brief", detail="Detail"))


@pytest.fixture
def case(tmp_path, monkeypatch):
    store = Store(tmp_path)
    s = store.load()
    s.topics = [Topic(id=1, name="First", phrases=["test"])]
    store.save(s)
    items = reports("Opening", 3)
    monkeypatch.setattr(p, "gather", lambda *args: (items, []))
    monkeypatch.setattr(p, "article_text", lambda url: (url + " ") * 210)
    monkeypatch.setattr(p, "expand", lambda *args: [], raising=False)
    return store, Fake(), items


def reports(key, count):
    return [Item(f"{key} report {i}", f"https://publisher{i}.example/{key}", f"Daily {i}", "", NOW, "")
            for i in range(count)]


def run(case):
    return p.build(*case[:2], "morning", NOW)


def test_quiet_topic(case):
    case[2].clear()
    assert run(case).sections[0].events == []


def test_limit_and_unknown_numbers(case):
    for i in range(8):
        case[2].extend(reports(str(i), 3))
    events = run(case).sections[0].events
    assert len(events) == 3
    assert all(e.sources[0] in case[2] for e in events)


def test_first_topic_keeps_story(case):
    s = case[0].load()
    s.topics.append(Topic(id=2, name="Second", phrases=["test"]))
    case[0].save(s)
    assert [len(section.events) for section in run(case).sections] == [1, 0]


def test_undated_item_considered_once(case):
    for item in case[2]:
        item.published = None
    d = run(case)
    assert d.sections[0].events
    case[0].remember(d)
    assert not run(case).sections[0].events


def test_repeat_and_update(case):
    case[0].remember(run(case))
    assert not run(case).sections[0].events
    case[1].update = True
    assert run(case).sections[0].events[0].update


def test_headline_only(case, monkeypatch):
    monkeypatch.setattr(p, "article_text", lambda url: "short preview")
    assert not run(case).sections[0].events


def test_same_outlet_twice_is_not_enough(case):
    case[2][0].outlet = case[2][1].outlet
    assert not run(case).sections[0].events


def test_rank_and_limit_sources(case):
    case[2].extend(reports("Major", 7))
    events = run(case).sections[0].events
    assert [len(e.sources) for e in events] == [5, 3]
    assert all(i.readable for e in events for i in e.sources)


def test_search_fills_gap(case, monkeypatch):
    third = case[2].pop()
    monkeypatch.setattr(p, "expand", lambda *args: [third])
    assert len(run(case).sections[0].events[0].sources) == 3


def test_unverified_report_dropped(case, monkeypatch):
    real = case[1].complete
    def respond(instructions, data):
        if "candidates" in json.loads(data):
            return '{"verified":[1,2,2,999]}'
        return real(instructions, data)
    monkeypatch.setattr(case[1], "complete", respond)
    assert not run(case).sections[0].events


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


def test_reprints_do_not_count_as_separate_reports(case, monkeypatch):
    monkeypatch.setattr(p, "article_text", lambda url: "same article " * 160)
    assert not run(case).sections[0].events


def test_writer_receives_full_text_and_no_preview(case, monkeypatch):
    for i in case[2]:
        i.preview = "unverified preview"
    monkeypatch.setattr(p, "article_text", lambda url: (url + " ") * 420 + "last paragraph")
    assert run(case).sections[0].events
    assert all(row["text"].endswith("last paragraph") and "preview" not in row
               for row in case[1].last["sources"])
