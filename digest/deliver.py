import smtplib
import ssl
from email.message import EmailMessage

import httpx

from .render import email_html, filename, markdown, telegram_messages, title


class DeliveryError(Exception):
    def __init__(self, channel, start_at=0):
        super().__init__(channel + " delivery failed")
        self.start_at = start_at


def send_email(store, d):
    if not any(s.topic.email for s in d.sections):
        return
    config = store.load().email
    msg = EmailMessage()
    msg["Subject"] = title(d)
    msg["From"] = config.username
    msg["To"] = config.to
    md = markdown(d)
    msg.set_content(md)
    msg.add_alternative(email_html(d), subtype="html")
    msg.add_attachment(md.encode(), maintype="text", subtype="markdown",
                       filename=filename(d) + ".md", params={"charset": "utf-8"})
    try:
        with smtplib.SMTP(config.host, config.port, timeout=30) as server:
            server.starttls(context=ssl.create_default_context())
            server.login(config.username, store.get_secret("email_password") or "")
            server.send_message(msg)
    except (OSError, ValueError, RuntimeError):
        raise DeliveryError("Email") from None


class Bot:
    def __init__(self, token, client=None):
        self.token = token
        self.client = client or httpx

    def call(self, method, **params):
        try:
            response = self.client.post(f"https://api.telegram.org/bot{self.token}/{method}",
                                        json=params, timeout=45)
            response.raise_for_status()
            data = response.json()
            if data["ok"]:
                return data["result"]
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError):
            pass
        raise DeliveryError("Telegram")


def send_telegram(store, d, start_at=0, progress=None):
    bot = Bot(store.get_secret("news_token"))
    chat = store.get_secret("news_chat")
    try:
        messages = telegram_messages(d)
    except ValueError:
        raise DeliveryError("Telegram", start_at) from None
    for index in range(start_at, len(messages)):
        try:
            bot.call("sendMessage", chat_id=chat, text=messages[index], parse_mode="HTML",
                     link_preview_options={"is_disabled": True})
        except DeliveryError:
            raise DeliveryError("Telegram", index) from None
        if progress:
            progress(index + 1)
    return len(messages)
