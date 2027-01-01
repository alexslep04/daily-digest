import logging
import threading
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import TypeAdapter

from .ai import AIError, connect
from .deliver import Bot, DeliveryError, send_email, send_telegram
from .pipeline import Digest, build

_lock = threading.Lock()
_digests = TypeAdapter(Digest)
_delays = (15, 60, 180)


@dataclass(frozen=True)
class Slot:
    name: str
    day: date
    manual: str = ""

    @property
    def key(self):
        return self.manual or f"{self.day}-{self.name}"


def _schedule(settings, now, days=2):
    zone = ZoneInfo(settings.timezone)
    today = now.astimezone(zone).date()
    for offset in reversed(range(days)):
        day = today - timedelta(days=offset)
        for name in ("morning", "night"):
            local = datetime.combine(day, getattr(settings, name), zone)
            # UTC comparisons avoid repeated wall times and move nonexistent times forward.
            yield Slot(name, day), local.astimezone(UTC)


def due(settings, runs, now):
    for slot, when in _schedule(settings, now):
        if slot.key not in runs and timedelta() <= now.astimezone(UTC) - when < timedelta(hours=4):
            return slot
    return None


def notify(store, text):
    Bot(store.get_secret("news_token")).call("sendMessage", chat_id=store.get_secret("news_chat"),
                                           text=text)


def _finish(store, slot, state, now):
    state.pop("retry", None)
    state["finished"] = now.timestamp()
    state.pop("digest", None)
    store.save_run(slot.key, state)


def _retry(store, slot, state, now, error, reset=None):
    attempt = state.get("attempt", 0)
    state["error"] = error
    if attempt >= len(_delays):
        state["notice"] = f"Daily Digest missed {slot.day} {slot.name} delivery ({error})."
        store.save_run(slot.key, state)
        _notice(store, slot, state, now)
        return
    retry = now + timedelta(minutes=_delays[attempt])
    if reset and reset > now:
        retry = reset
    state.update(attempt=attempt + 1, retry=retry.timestamp())
    store.save_run(slot.key, state)


def _notice(store, slot, state, now):
    try:
        notify(store, state["notice"])
    except DeliveryError:
        state["retry"] = now.timestamp() + 3600
        store.save_run(slot.key, state)
    else:
        del state["notice"]
        _finish(store, slot, state, now)


def run(store, slot, now, record=True, sender_store=None, shared_chatgpt_store=None):
    with _lock:
        state = store.runs().get(slot.key, dict(started=now.timestamp(), day=str(slot.day),
                                                name=slot.name, record=record))
        if "finished" in state or state.get("retry", 0) > now.timestamp():
            return
        if "notice" in state:
            return _notice(store, slot, state, now)
        if "digest" not in state:
            if not any(not t.paused and getattr(t, slot.name) and (t.email or t.telegram)
                       for t in store.load().topics):
                state["skipped"] = True
                return _finish(store, slot, state, now)
            store.save_run(slot.key, state)
            try:
                digest = build(store, connect(store, shared_chatgpt_store=shared_chatgpt_store),
                               slot.name, now)
            except AIError as exc:
                return _retry(store, slot, state, now, exc.kind, exc.retry_at)
            digest.day = slot.day
            state.update(digest=_digests.dump_json(digest).decode(), problems=digest.problems, attempt=0)
            store.save_run(slot.key, state)
        else:
            digest = _digests.validate_json(state["digest"])

        def progress(count):
            state["index"] = count
            store.save_run(slot.key, state)

        failed = []
        for channel in ("email", "telegram"):
            if state.get(channel) or not any(getattr(s.topic, channel) for s in digest.sections):
                continue
            try:
                if channel == "email":
                    send_email(store, digest, sender_store=sender_store)
                else:
                    send_telegram(store, digest, state.get("index", 0), progress=progress)
            except DeliveryError as exc:
                if channel == "telegram":
                    progress(exc.start_at)
                failed.append(channel)
                continue
            state[channel] = True
            store.save_run(slot.key, state)
        if state.get("record", True) and (state.get("email") or state.get("telegram")):
            delivered = [s for s in digest.sections if
                         (s.topic.email and state.get("email")) or
                         (s.topic.telegram and state.get("telegram"))]
            store.remember(replace(digest, sections=delivered,
                                   undated=[url for section in delivered for url in section.undated]))
        if failed:
            return _retry(store, slot, state, now, " and ".join(failed))
        state.pop("error", None)
        _finish(store, slot, state, now)


def send_now(store, record=True, sender_store=None, shared_chatgpt_store=None):
    now = datetime.now(UTC)
    slot = max((pair for pair in _schedule(store.load(), now) if pair[1] <= now),
               key=lambda pair: pair[1])[0]
    day = now.astimezone(ZoneInfo(store.load().timezone)).date()
    run(store, Slot(slot.name, day, uuid4().hex), now, record=record,
        sender_store=sender_store, shared_chatgpt_store=shared_chatgpt_store)


class Scheduler:
    def __init__(self, store, stores=None, shared_ai=None):
        self.store = store
        self.stores = stores
        self.shared_ai = shared_ai
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join()

    def tick(self, now, store=None, shared_chatgpt_store=None):
        target = store or self.store
        settings = target.load()
        runs = target.runs()
        last = target.last_tick(now)
        if now - last >= timedelta(hours=4):
            for missed, when in _schedule(settings, now, (now - last).days + 2):
                if (last < when <= now - timedelta(hours=4) and missed.key not in runs
                        and any(not t.paused and getattr(t, missed.name) for t in settings.topics)):
                    state = dict(started=now.timestamp(), name=missed.name, day=str(missed.day),
                                 error="Offline", notice=f"Missed {missed.day} {missed.name} while offline.")
                    _notice(target, missed, state, now)
        for key, state in runs.items():
            if "finished" not in state and state.get("retry", 0) <= now.timestamp():
                run(target, Slot(state["name"], date.fromisoformat(state["day"]), key), now,
                    sender_store=self.store, shared_chatgpt_store=shared_chatgpt_store)
        slot = due(settings, runs, now)
        if slot:
            run(target, slot, now, sender_store=self.store,
                shared_chatgpt_store=shared_chatgpt_store)

    def _loop(self):
        while not self.stop_event.is_set():
            targets = self.stores() if self.stores else [self.store]
            for target in targets:
                try:
                    shared = self.store if (self.shared_ai and self.shared_ai(target)) else None
                    self.tick(datetime.now(UTC), target, shared_chatgpt_store=shared)
                except Exception as exc:
                    logging.error("Scheduler failed (%s)", type(exc).__name__)
            self.stop_event.wait(30)
