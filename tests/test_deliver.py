from unittest.mock import MagicMock

import httpx
import pytest

from digest import deliver
from digest.render import markdown
from digest.settings import Settings
from test_render import sample


def test_attachment_name_and_content(sample, monkeypatch):
    smtp = MagicMock()
    monkeypatch.setattr(deliver.smtplib, "SMTP", smtp)
    store = MagicMock()
    store.load.return_value = Settings()
    store.get_secret.return_value = "dummy"
    deliver.send_email(store, sample)
    server = smtp.return_value.__enter__.return_value
    server.starttls.assert_called_once()
    msg = server.send_message.call_args.args[0]
    attachment, = msg.iter_attachments()
    assert attachment.get_filename() == "digest-2026-01-01-morning.md"
    assert attachment.get_payload(decode=True).decode() == markdown(sample)


def test_token_never_in_error_text():
    def fail(request):
        return httpx.Response(403, text=str(request.url))
    with httpx.Client(transport=httpx.MockTransport(fail)) as client:
        with pytest.raises(deliver.DeliveryError) as exc:
            deliver.Bot("synthetic-token", client).call("getMe")
    assert "synthetic-token" not in str(exc.value)


def test_resumes_after_partial_delivery(sample, monkeypatch):
    bot = MagicMock()
    monkeypatch.setattr(deliver, "Bot", bot)
    monkeypatch.setattr(deliver, "telegram_messages", lambda d: ["a", "b", "c"])
    assert deliver.send_telegram(MagicMock(), sample, start_at=1) == 3
    assert [c.kwargs["text"] for c in bot.return_value.call.call_args_list] == ["b", "c"]
