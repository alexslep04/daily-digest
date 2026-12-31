from dataclasses import dataclass
from datetime import time
from typing import TYPE_CHECKING, Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, TypeAdapter, field_validator, model_validator
from tzlocal import get_localzone_name

if TYPE_CHECKING:
    from .store import Store


class InvalidChange(ValueError):
    pass


class StaleChange(InvalidChange):
    pass


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


Name = Annotated[str, Field(min_length=1)]


class Source(Model):
    name: Name
    feed_url: str
    origin: Literal["found", "owner"] = "owner"
    blocked: bool = False
    failures: int = 0
    last_chosen: float = 0

    @field_validator("feed_url")
    @classmethod
    def check_url(cls, value):
        TypeAdapter(HttpUrl).validate_python(value)
        return value


class Search(Model):
    name: Name
    sites: list[str] = []
    specialists: list[str] = []
    phrases: list[str] = []
    sources: list[Source] = []


class Topic(Search):
    id: int
    note: str = ""
    morning: bool = True
    night: bool = True
    email: bool = True
    telegram: bool = True
    paused: bool = False
    subtopics: list[Search] = []

    @field_validator("subtopics", mode="before")
    @classmethod
    def parse_subtopics(cls, values):
        if not isinstance(values, list):
            raise ValueError("Expected a list of subtopics")
        return [dict(name=v) if isinstance(v, str) else v for v in values]

    @model_validator(mode="after")
    def unique_names(self):
        names = [self.name.casefold()] + [s.name.casefold() for s in self.subtopics]
        if len(set(names)) != len(names):
            raise ValueError("Duplicate subtopic")
        return self


class AIConfig(Model):
    kind: Literal["chatgpt", "compatible"] = "chatgpt"
    base_url: str = ""
    model: str = ""
    compatible_model: str = ""
    fallback: bool = False

    @field_validator("base_url")
    @classmethod
    def check_url(cls, value):
        if value:
            TypeAdapter(HttpUrl).validate_python(value)
        return value


class EmailConfig(Model):
    host: Name = "smtp.gmail.com"
    port: int = Field(default=587, ge=1, le=65535)
    username: str = ""
    to: str = ""

    @field_validator("username", "to")
    @classmethod
    def single_line(cls, value):
        if "\r" in value or "\n" in value:
            raise ValueError("Expected one line")
        return value


class Settings(Model):
    topics: list[Topic] = []
    morning: time = time(7)
    night: time = time(20)
    timezone: str = Field(default_factory=get_localzone_name)
    ai: AIConfig = AIConfig()
    email: EmailConfig = EmailConfig()
    version: int = 0

    @model_validator(mode="after")
    def check(self):
        ZoneInfo(self.timezone)
        if self.morning == self.night:
            raise ValueError("Choose different digest times")
        for t in (self.morning, self.night):
            if t.tzinfo or t.second or t.microsecond:
                raise ValueError("Use local hours and minutes")
        if len({t.name.casefold() for t in self.topics}) != len(self.topics):
            raise ValueError("Topic already exists")
        return self


@dataclass
class Change:
    action: str
    target: str | None
    values: dict


ACTIONS = {"add_topic", "edit_topic", "delete_topic", "add_source", "remove_source",
           "block_source", "set_schedule", "set_ai", "set_email"}


def _updated(settings: Settings, change: Change) -> Settings:
    action, target, values = change.action, change.target, change.values
    data = settings.model_dump()
    topics = data["topics"]
    if action not in ACTIONS or not isinstance(values, dict):
        raise InvalidChange("Unknown change")
    if action == "set_schedule":
        if values.keys() - {"morning", "night", "timezone"}:
            raise InvalidChange("Unknown schedule field")
        data.update(values)
    elif action in {"set_ai", "set_email"}:
        data[action[4:]].update(values)
    elif action == "add_topic":
        if "id" in values:
            raise InvalidChange("Topic IDs are assigned automatically")
        topics.append(dict(values, id=settings.version + 1))
    else:
        name = (target or "").strip().casefold()
        topic = next((t for t in topics if t["name"].casefold() == name), None)
        if topic is None:
            raise InvalidChange("Topic not found")
        if action == "edit_topic":
            if values.keys() & {"id", "sources"}:
                raise InvalidChange("Use source actions to change feeds")
            if any(k in values and values[k] != topic[k] for k in ("name", "note")):
                topic.update(phrases=[], sites=[], specialists=[])
                topic["sources"] = [s for s in topic["sources"] if s["blocked"] or s["origin"] == "owner"]
                topic["subtopics"] = [dict(name=sub["name"]) for sub in topic["subtopics"]]
            if "subtopics" in values and isinstance(values["subtopics"], list):
                saved = {sub["name"]: sub for sub in topic["subtopics"]}
                values = dict(values, subtopics=[saved.get(v, v) if isinstance(v, str) else v
                                                 for v in values["subtopics"]])
            topic.update(values)
        elif action == "delete_topic":
            if values:
                raise InvalidChange("Unexpected delete options")
            topics.remove(topic)
        else:
            sources = topic["sources"]
            url = values.get("feed_url")
            source = next((s for s in sources if s["feed_url"] == url), None)
            if action == "add_source":
                if source:
                    raise InvalidChange("Feed already exists")
                sources.append(values)
            elif source is None or set(values) != {"feed_url"}:
                raise InvalidChange("Choose an existing feed URL")
            elif action == "remove_source":
                sources.remove(source)
            else:
                source["blocked"] = True
    try:
        return Settings.model_validate(data)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise InvalidChange("Invalid setting") from exc


def apply_change(store: "Store", change: Change, expected_version: int | None = None) -> Settings:
    current = store.load()
    if expected_version is not None and current.version != expected_version:
        raise StaleChange("Settings changed. Review the latest values first.")
    return store.save(_updated(current, change))


def describe(settings: Settings, change: Change) -> str:
    _updated(settings, change)
    parts = [change.action.replace("_", " ").capitalize()]
    if change.target:
        parts.append(change.target)
    parts.extend(f"{key} = {value}" for key, value in change.values.items())
    return ", ".join(parts)
