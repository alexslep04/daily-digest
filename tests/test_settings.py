from datetime import time

import pytest
from tzlocal import get_localzone_name

from digest.settings import Change, InvalidChange, StaleChange, apply_change, describe
from digest.store import Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path)


def test_defaults(store):
    s = store.load()
    assert (s.morning, s.night, s.topics) == (time(7), time(20), [])
    assert s.timezone == get_localzone_name()


def test_change_times(store):
    s = apply_change(store, Change("set_schedule", None, {"morning": "08:30"}))
    assert (s.morning, s.night) == (time(8, 30), time(20))
    assert store.load() == s


def test_bad_values_change_nothing(store):
    for v in ({"morning": "25:00"}, {"timezone": "Mars/Base"}, {"morning": "20:00"},
              {"version": 99}, {"night": "12:00+02:00"}):
        with pytest.raises(InvalidChange):
            apply_change(store, Change("set_schedule", None, v))
    assert store.load().morning == time(7)


def test_topic_names_and_sources(store):
    apply_change(store, Change("add_topic", None, {"name": "Example"}))
    change = Change("edit_topic", "EXAMPLE", {"paused": True})
    assert "paused" in describe(store.load(), change)
    assert apply_change(store, change).topics[0].paused
    with pytest.raises(InvalidChange):
        apply_change(store, Change("add_topic", None, {"name": "example"}))
    url = "https://example.org/feed"
    apply_change(store, Change("add_source", "Example", {"name": "Test", "feed_url": url}))
    s = apply_change(store, Change("block_source", "Example", {"feed_url": url}))
    assert s.topics[0].sources[0].blocked
    s = apply_change(store, Change("remove_source", "Example", {"feed_url": url}))
    assert not s.topics[0].sources
    assert not apply_change(store, Change("delete_topic", "Example", {})).topics


def test_stale_version_refused(store):
    old = store.load().version
    apply_change(store, Change("set_ai", None, {"kind": "compatible"}), old)
    with pytest.raises(StaleChange):
        apply_change(store, Change("set_email", None, {"port": 2525}), old)
    assert store.load().email.port == 587


def test_secret_not_readable_in_database_file(store, tmp_path):
    value = "synthetic-test-value"
    store.set_secret("ai_key", value)
    assert Store(tmp_path).get_secret("ai_key") == value
    assert all(value.encode() not in f.read_bytes() for f in tmp_path.iterdir() if f.is_file())
    store.set_secret("page_password", value)
    assert store.verify_password(value)
    assert not store.verify_password("incorrect")
    assert store.get_secret("page_password") != value


def test_topic_filter_change_refreshes_search(store):
    apply_change(store, Change("add_topic", None, dict(name="Test", phrases=["old"], sites=["old"])))
    s = apply_change(store, Change("edit_topic", "Test", dict(note="new focus")))
    assert not s.topics[0].phrases and not s.topics[0].sites
