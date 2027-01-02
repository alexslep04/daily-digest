import calendar
from io import BytesIO
import json
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from difflib import SequenceMatcher
from functools import lru_cache
from urllib.parse import parse_qs, quote_plus, urljoin, urlsplit

import feedparser
from lxml import html, etree
from pydantic import BaseModel, Field

from .ai import ask_json
from .fetch import FetchError, article_text, get
from .settings import Source, Topic


@dataclass
class Item:
    title: str
    url: str
    outlet: str
    outlet_url: str
    published: datetime | None
    preview: str
    readable: bool = False


class TopicPlan(BaseModel):
    phrases: list[str] = Field(min_length=2, max_length=4)
    sites: list[str]
    specialists: list[str]


def plan_topic(ai, topic):
    return ask_json(ai, "Preserve specific names, terminology and constraints from the interest. Suggest 2-4 natural news searches and up to 8 relevant outlet "
                    "and official homepage HTTPS URLs. Only include specialists that fit from "
                    "huggingface_models, huggingface_papers, arxiv, hacker_news, federal_register.",
                    {"topic": topic.name, "filter": topic.note}, TopicPlan)


def prepare(ai, topic):
    if not topic.phrases:
        plan = plan_topic(ai, topic)
        topic.phrases, topic.sites, topic.specialists = plan.phrases, plan.sites, plan.specialists


def _home(url):
    try:
        p = urlsplit(url)
        if p.scheme in {"http", "https"} and p.hostname and not p.username:
            return f"{p.scheme}://{p.netloc}"
    except ValueError:
        pass
    return ""


def _plain(text):
    if not text:
        return ""
    return " ".join(html.fromstring("<div>" + text + "</div>").text_content().split())[:600]


def _feed(raw, url, name=""):
    feed = feedparser.parse(BytesIO(raw))
    if not feed.get("version"):
        raise FetchError()
    items = []
    for entry in feed.entries:
        link = urljoin(url, entry.get("link", ""))
        if not _home(link) or not entry.get("title"):
            continue
        if urlsplit(url).hostname == "www.bing.com":
            link = parse_qs(urlsplit(link).query).get("url", [link])[0]
        if not _home(link):
            continue
        source = entry.get("source", {})
        outlet = name or source.get("title") or entry.get("news_source") or feed.feed.get("title") or _home(link)
        home = _home(source.get("href", "")) or _home(link)
        date = entry.get("published_parsed") or entry.get("updated_parsed")
        stamp = datetime.fromtimestamp(calendar.timegm(date), UTC) if date else None
        title = entry.title.removesuffix(" - " + outlet)
        items.append(Item(title, link, outlet, home, stamp, _plain(entry.get("summary"))))
    return items


def discover_feed(site_url: str) -> str | None:
    home = _home(site_url)
    if not home:
        return None
    candidates = []
    try:
        root = html.fromstring(get(home))
        candidates = [urljoin(home, el.get("href")) for el in root.xpath(
            '//link[@type="application/rss+xml"][@href]')
            if "comment" not in str(el.attrib).lower()]
    except (FetchError, etree.LxmlError, ValueError, TypeError):
        pass
    for url in dict.fromkeys(candidates[:4] + [home + "/feed/", home + "/rss"]):
        try:
            if any(article_text(i.url) for i in _feed(get(url), url)[:3]):
                return url
        except (FetchError, etree.LxmlError, ValueError, TypeError):
            continue
    return None


def _special(raw, key):
    rows = json.loads(raw)
    if key == "federal_register":
        rows = rows["results"]
    for row in rows:
        stamp = row.get("publishedAt") or row.get("createdAt") or row.get("publication_date")
        published = datetime.fromisoformat(stamp).replace(tzinfo=UTC) if stamp else None
        if key == "federal_register":
            yield Item(row["title"], row["html_url"], "Federal Register", _home(row["html_url"]),
                       published, row.get("abstract") or "")
        else:
            paper = row.get("paper", row)
            path = "papers/" if key == "huggingface_papers" else ""
            yield Item(paper.get("title") or paper["id"], "https://huggingface.co/" + path + paper["id"],
                       "Hugging Face", "https://huggingface.co", published, paper.get("summary", "")[:600])


def _requests(topic, since):
    days = max(1, min(3, (datetime.now(UTC) - since).days + 1))
    for phrase in topic.phrases or [topic.name]:
        q = quote_plus(phrase)
        yield f"https://news.google.com/rss/search?q={q}+when:{days}d&hl=en-US&gl=US&ceid=US:en", "", ""
        yield f"https://www.bing.com/news/search?q={q}&format=rss", "", ""
    q = quote_plus(topic.name)
    urls = {
        "huggingface_models": "https://huggingface.co/api/models?sort=createdAt&direction=-1&limit=50",
        "huggingface_papers": "https://huggingface.co/api/daily_papers",
        "arxiv": f"https://export.arxiv.org/api/query?search_query=all:{q}&sortBy=submittedDate&sortOrder=descending&max_results=20",
        "hacker_news": "https://news.ycombinator.com/rss",
        "federal_register": f"https://www.federalregister.gov/api/v1/documents.json?conditions[term]={q}",
    }
    for key in topic.specialists:
        if key in urls:
            yield urls[key], "", key
    for s in topic.sources:
        if not s.blocked:
            yield s.feed_url, s.name, ""


def normal(text):
    return re.sub(r"[^\w]+", " ", text.casefold()).strip()


def _blocked(topic, item):
    return any(s.blocked and (normal(s.name) == normal(item.outlet)
               or _home(s.feed_url) == item.outlet_url) for s in topic.sources)


def collect(topic, since, download=None):
    download = download or get
    errors = []
    items = []
    feeds = {}

    def read(job):
        url, name, key = job
        try:
            raw = download(url)
            if key.startswith("huggingface") or key == "federal_register":
                return list(_special(raw, key))
            return _feed(raw, url, name)
        except (FetchError, etree.LxmlError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
            return None

    jobs = list(_requests(topic, since))
    with ThreadPoolExecutor(8) as pool:
        for (url, name, key), batch in zip(jobs, pool.map(read, jobs)):
            if name:
                source = next(s for s in topic.sources if s.feed_url == url)
                source.failures = source.failures + 1 if batch is None else 0
            if batch is None:
                errors.append(f"Could not read {name or key or _home(url)}")
                continue
            for item in batch:
                if _blocked(topic, item) or (item.published and item.published < since):
                    continue
                if name:
                    feeds.setdefault(normal(name), []).append(item)
                items.append(item)

    for index, item in enumerate(items):
        if _home(item.url) == "https://news.google.com":
            for direct in feeds.get(normal(item.outlet), []):
                if SequenceMatcher(None, normal(item.title), normal(direct.title)).ratio() >= .9:
                    items[index] = direct
                    break
    return list({i.url: i for i in items}.values()), errors


def refresh_sources(topic, items):
    now = time.time()
    sources = [s for s in topic.sources if s.origin == "owner" or s.blocked or (
        s.failures < 5 and (not s.last_chosen or now - s.last_chosen < 14 * 86400))]
    known = {_home(s.feed_url) for s in topic.sources}
    names = {normal(s.name) for s in topic.sources}
    counts = Counter((i.outlet_url, i.outlet) for i in items)
    candidates = {url: name for (url, name), count in counts.most_common() if count >= 2}
    for site in topic.sites:
        home = _home(site)
        if home:
            candidates.setdefault(home, urlsplit(home).hostname.removeprefix("www."))
    sites = [u for u, n in candidates.items() if u and u not in known and normal(n) not in names
             and u not in {"https://news.google.com", "https://www.bing.com"}][:12]
    with ThreadPoolExecutor(8) as pool:
        for site, feed in zip(sites, pool.map(discover_feed, sites)):
            if feed and _home(feed) not in known:
                sources.append(Source(name=candidates[site], feed_url=feed, origin="found", last_chosen=now))
                known.add(_home(feed))
    return sources


def gather(topic, since, download):
    items, errors = collect(topic, since, download)
    old = topic.sources
    topic.sources = refresh_sources(topic, items)
    if topic.sources != old:
        # Reuse cached searches while matching results to the newly found feeds.
        for s in topic.sources:
            if s in old and s.failures:
                s.failures -= 1
        return collect(topic, since, download)
    return items, errors


def report(ai, name):
    topic = Topic(id=1, name=name)
    prepare(ai, topic)
    items, problems = gather(topic, datetime.now(UTC) - timedelta(days=1), lru_cache(None)(get))
    for source in topic.sources:
        print(source.name, source.feed_url, flush=True)
    sample = {}
    for i in items:
        if _home(i.url) != "https://news.google.com":
            sample.setdefault(i.outlet, i.url)
    with ThreadPoolExecutor(8) as pool:
        readable = [n for n, text in zip(sample, pool.map(article_text, sample.values())) if text]
    print("Outlets:", sorted({i.outlet for i in items}))
    print("Readable:", len(readable), readable)
    print("Problems:", problems)


def _direct(item, download):
    if _home(item.url) != "https://news.google.com":
        return item
    # Look for the actual report on the publisher's public homepage.
    home = _home(item.outlet_url)
    if not home or home == "https://news.google.com":
        return None
    try:
        page = html.fromstring(download(home))
        title = normal(item.title)
        for anchor in page.xpath("//a[@href]"):
            label = normal(anchor.text_content())
            url = urljoin(home, anchor.get("href"))
            if _home(url) != home or not label:
                continue
            if title in label or SequenceMatcher(None, label, title).ratio() >= .88:
                return replace(item, url=url)
    except (FetchError, etree.LxmlError, ValueError, TypeError):
        pass
    return None


def expand(topic, query, start, download, problems):
    search = Topic(id=topic.id, name=topic.name, phrases=[" ".join(query.split()[:4])],
                   sources=[s for s in topic.sources if s.blocked])
    results, errors = collect(search, start, download)
    problems.extend(errors)
    distinct = {}
    for i in sorted(results, key=lambda i: _home(i.url) == "https://news.google.com"):
        distinct.setdefault(normal(i.outlet), i)
    with ThreadPoolExecutor(8) as pool:
        found = pool.map(lambda i: _direct(i, download), list(distinct.values())[:18])
        return [i for i in found if i and not _blocked(topic, i)]
