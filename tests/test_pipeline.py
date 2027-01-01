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
        if "candidate" in self.last:
            return json.dumps({"status": getattr(self, "dedupe_status", "new")})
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
    assert len(events) == 5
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


def test_velocity_is_a_tiebreaker(case):
    stale = reports("Older", 3)
    for i in stale:
        i.published = NOW - timedelta(hours=6)
    case[2][:] = stale + reports("Recent", 3) + reports("Broad", 6)
    events = run(case).sections[0].events
    assert [(e.coverage, e.velocity) for e in events] == [(6, 6), (3, 3), (3, 0)]


def test_general_and_subtopics(case, monkeypatch):
    from digest.settings import Change, apply_change
    from digest.render import markdown, email_html, telegram_messages
    apply_change(case[0], Change("edit_topic", "First", {"subtopics": ["Special", "Quiet"]}))
    calls = []
    def gather(topic, *args):
        calls.append(topic.name)
        if topic.name == "First":
            return reports("General", 4), []
        if topic.name == "Quiet":
            return [], []
        return reports("General", 4) + sum([reports(str(n), 3) for n in range(5)], []), []
    monkeypatch.setattr(p, "prepare", lambda *args: None)
    monkeypatch.setattr(p, "gather", gather)
    d = run(case)
    assert calls == ["First", "Special", "Quiet"]
    assert [e.subtopic for e in d.sections[0].events] == ["", "Special", "Special", "Special"]
    for text in [markdown(d), email_html(d), "".join(telegram_messages(d))]:
        assert "General developments" in text and "Special" in text and "Quiet" not in text
        assert "4 outlets covering" in text and "4 sources reviewed" in text


def test_repeated_outlet_counts_once():
    items = reports("Older", 3)
    items[0].published = NOW - timedelta(hours=4)
    items.append(Item("Another", "https://other.example", "Daily 0", "", NOW, ""))
    assert p.coverage(items, NOW) == (3, 2)


def test_flexible_budget_keeps_general_and_variety():
    events = [p.Event(str(n), "", "", [], subtopic=label, coverage=10-n)
              for label in ("", "A", "B", "C") for n in range(5 if not label else 3)]
    selected = p.balance(events)
    assert len(selected) == 8
    assert sum(not e.subtopic for e in selected) == 5
    assert {e.subtopic for e in selected} == {"", "A", "B", "C"}


def test_subtopic_validation_and_search_cache(case):
    from digest.settings import Change, InvalidChange, apply_change
    store = case[0]
    with pytest.raises(InvalidChange):
        apply_change(store, Change("edit_topic", "First", {"subtopics": ["One", "one"]}))
    s = apply_change(store, Change("edit_topic", "First", {"subtopics": ["One"]}))
    s.topics[0].subtopics[0].phrases = ["Specific terms"]
    store.save(s)
    s = apply_change(store, Change("edit_topic", "First", {"subtopics": ["One", "Two"]}))
    assert s.topics[0].subtopics[0].phrases == ["Specific terms"]


def test_dedupe_drops_reworded_duplicate_and_keeps_update(case):
    first = run(case)
    case[0].remember(first)
    # Different URLs and wording, simulating another outlet covering the same story
    case[2][:] = reports("DifferentWording", 3)
    case[1].dedupe_status = "duplicate"
    assert run(case).sections[0].events == []

    case[1].dedupe_status = "update"
    events = run(case).sections[0].events
    assert len(events) == 1 and events[0].update is True


def test_dedupe_fails_open_on_invalid_json(case, monkeypatch):
    case[0].remember(run(case))
    case[2][:] = reports("FreshStory", 3)
    real = case[1].complete

    def bad_dedupe(instructions, data):
        if "candidate" in json.loads(data):
            return "not valid json"
        return real(instructions, data)

    monkeypatch.setattr(case[1], "complete", bad_dedupe)
    events = run(case).sections[0].events
    assert len(events) == 1
