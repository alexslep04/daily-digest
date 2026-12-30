from datetime import UTC, datetime, time, timedelta
from unittest.mock import Mock

import pytest
from digest import scheduler as s
from digest.ai import AIError
from digest.deliver import DeliveryError
from digest.pipeline import Digest, Section
from digest.settings import Settings, Topic
from digest.store import Store

NOW = datetime(2026, 3, 8, 7, tzinfo=UTC)


def test_due_once_and_reschedule():
    settings = Settings(timezone="UTC")
    slot = s.due(settings, {}, NOW)
    assert slot.name == "morning"
    settings.morning = time(8)
    assert not s.due(settings, {}, NOW)
    later = NOW + timedelta(hours=1)
    assert s.due(settings, {}, later)
    assert not s.due(settings, {slot.key: {}}, later)


def test_catchup():
    settings = Settings(timezone="UTC")
    assert s.due(settings, {}, NOW + timedelta(minutes=239))
    assert not s.due(settings, {}, NOW + timedelta(minutes=241))


@pytest.mark.parametrize("day,hour", [("2026-03-08", 7), ("2026-11-01", 7)])
def test_clock_changes(day, hour):
    settings = Settings(timezone="America/New_York", morning=time(2, 30))
    now = datetime.fromisoformat(day).replace(hour=hour, minute=30, tzinfo=UTC)
    slot = s.due(settings, {}, now)
    assert slot.name == "morning"
    assert not s.due(settings, {slot.key: {}}, now + timedelta(hours=1))


@pytest.fixture
def case(tmp_path, monkeypatch):
    store = Store(tmp_path)
    settings = Settings(timezone="UTC", topics=[Topic(id=1, name="Test")])
    store.save(settings)
    d = Digest("morning", NOW.date(), [Section(settings.topics[0], [])], [], NOW)
    for name in ["connect", "send_email", "send_telegram", "notify"]:
        monkeypatch.setattr(s, name, Mock(return_value=1))
    monkeypatch.setattr(s, "build", Mock(return_value=d))
    return store, s.due(settings, {}, NOW)


def test_retry_then_notify(case):
    store, slot = case
    s.build.side_effect = AIError("unavailable")
    now = NOW
    for minutes in (15, 60, 180):
        s.run(store, slot, now)
        now += timedelta(minutes=minutes)
        assert store.runs()[slot.key]["retry"] == now.timestamp()
    s.run(store, slot, now)
    s.notify.assert_called_once()
    assert not s.send_email.called


def test_limit(case):
    store, slot = case
    reset = NOW + timedelta(hours=2)
    s.build.side_effect = AIError("limit", reset)
    s.run(store, slot, NOW)
    assert store.runs()[slot.key]["retry"] == reset.timestamp()


def test_restart_after_failed_email(case, tmp_path):
    store, slot = case
    s.send_email.side_effect = [DeliveryError("Email"), None]
    s.run(store, slot, NOW)
    s.run(Store(tmp_path), slot, NOW + timedelta(minutes=15))
    assert s.send_email.call_count == 2
    s.send_telegram.assert_called_once()
    s.build.assert_called_once()
    assert store.last_success(1) == NOW


def test_restart_mid_send(case, tmp_path):
    store, slot = case
    s.send_telegram.side_effect = [KeyboardInterrupt(), 1]
    with pytest.raises(KeyboardInterrupt):
        s.run(store, slot, NOW)
    s.run(Store(tmp_path), slot, NOW)
    s.send_email.assert_called_once()
    s.build.assert_called_once()


def test_no_topics(case):
    store, slot = case
    settings = store.load()
    settings.topics = []
    store.save(settings)
    s.run(store, slot, NOW)
    assert not s.build.called and not s.send_email.called


def test_offline_notice_only_once(case):
    store, slot = case
    scheduler = s.Scheduler(store)
    scheduler.tick(NOW - timedelta(minutes=1))
    scheduler.tick(NOW + timedelta(hours=5))
    scheduler.tick(NOW + timedelta(hours=6))
    s.notify.assert_called_once()
    assert not s.build.called


def test_partial_delivery_remembers_only_delivered_topics(case):
    store, slot = case
    d = s.build.return_value
    d.sections.append(Section(Topic(id=2, name="Mail", telegram=False), []))
    s.send_email.side_effect = DeliveryError("Email")
    s.run(store, slot, NOW)
    assert store.last_success(1) == NOW
    assert store.last_success(2) is None
