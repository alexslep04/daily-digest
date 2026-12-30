from datetime import date

import pytest

from digest.pipeline import Digest, Event, Item, Section, Topic
from digest.render import email_html, markdown, telegram_messages


@pytest.fixture
def sample():
    item = Item("Article", "https://example.org/a?b=1&c=2", 'Test & "Co"', "", None, "")
    event = Event("AT&T <b>", "AT&T <b>", "<script>alert()</script>", [item])
    return Digest("morning", date(2026, 1, 1), [Section(Topic(id=1, name="Example"), [event])], [])


def test_escaping(sample):
    msg = telegram_messages(sample)[0]
    assert "AT&amp;T &lt;b&gt;" in msg and "&amp;c=2" in msg
    assert "<script>" not in email_html(sample)
    assert "&lt;script&gt;" in email_html(sample)


def test_split_between_events(sample):
    sample.sections[0].events *= 60
    messages = telegram_messages(sample)
    assert len(messages) > 1
    assert all(len(m) <= 4096 and m.count("<a ") == m.count("</a>") for m in messages)
    assert sum(m.count("Sources:") for m in messages) == 60


def test_quiet_topic_and_channels(sample):
    section = sample.sections[0]
    section.events = []
    assert "Nothing major since the last digest." in telegram_messages(sample)[0]
    section.topic.telegram = False
    assert telegram_messages(sample) == []
    assert "Example" in markdown(sample)
    section.topic.email = False
    assert "Example" not in email_html(sample) and "Example" not in markdown(sample)
