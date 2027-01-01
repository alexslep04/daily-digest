import smtplib
import ssl
from email.message import EmailMessage

import httpx

from .render import email_html, filename, markdown, telegram_messages, title


class DeliveryError(Exception):
    def __init__(self, channel, start_at=0):
        super().__init__(channel + " delivery failed")
        self.start_at = start_at


def send_verification_email(sender_store, to_email: str, code: str):
    config = sender_store.load().email
    password = sender_store.get_secret("email_password") or ""
    if not config.username or not password:
        raise DeliveryError("Email")
    msg = EmailMessage()
    msg["Subject"] = "Your Daily Digest verification code"
    msg["From"] = config.username
    msg["To"] = to_email
    msg.set_content(f"Your Daily Digest verification code is: {code}\n\nThis code expires in 15 minutes.")
    try:
        with smtplib.SMTP(config.host, config.port, timeout=30) as server:
            server.starttls(context=ssl.create_default_context())
            server.login(config.username, password)
            server.send_message(msg)
    except (OSError, ValueError, RuntimeError):
        raise DeliveryError("Email") from None


def send_email(store, d, sender_store=None):
    if not any(s.topic.email for s in d.sections):
        return
    to = store.load().email.to
    sender = sender_store if (sender_store is not None and sender_store.load().email.username) else store
    config = sender.load().email
    msg = EmailMessage()
    msg["Subject"] = title(d)
    msg["From"] = config.username
    msg["To"] = to
    md = markdown(d)
    msg.set_content(md)
    msg.add_alternative(email_html(d), subtype="html")
    msg.add_attachment(md.encode(), maintype="text", subtype="markdown",
                       filename=filename(d) + ".md", params={"charset": "utf-8"})
    try:
        with smtplib.SMTP(config.host, config.port, timeout=30) as server:
            server.starttls(context=ssl.create_default_context())
            server.login(config.username, sender.get_secret("email_password") or "")
            server.send_message(msg)
    except (OSError, ValueError, RuntimeError):
        raise DeliveryError("Email") from None


class TelegramError(DeliveryError):
    def __init__(self, reason):
        super().__init__("Telegram")
        self.reason = reason


class Bot:
    def __init__(self, token, client=None):
        self.token = token
        self.client = client or httpx

    def call(self, method, **params):
        try:
            response = self.client.post(f"https://api.telegram.org/bot{self.token}/{method}",
                                        json=params, timeout=45)
            if response.status_code in (401, 404):
                raise TelegramError("Telegram rejected the bot token. Copy the complete current token from BotFather, including the digits before the colon.")
            if response.status_code == 429:
                raise TelegramError("Telegram's rate limit was reached. Wait a few minutes and try again.")
            if response.status_code == 409:
                raise TelegramError("Another connection is receiving this bot's updates. Check for another running bot or webhook.")
            if response.status_code >= 500:
                raise TelegramError("Telegram is temporarily unavailable. Try again shortly.")
            if response.is_error:
                raise TelegramError(f"Telegram declined the request (HTTP {response.status_code}).")
            data = response.json()
            if data["ok"]:
                return data["result"]
        except httpx.TimeoutException:
            raise TelegramError("The request to Telegram timed out. Try again.") from None
        except httpx.HTTPError:
            raise TelegramError("Could not reach Telegram. Check your internet connection.") from None
        except (httpx.InvalidURL, ValueError, KeyError, TypeError):
            pass
        raise TelegramError("Telegram returned an unexpected response. Try again.")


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
