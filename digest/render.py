import re
from html import escape
from urllib.parse import quote, urlsplit

QUIET = "Nothing major since the last digest."


def title(d):
    return f"{d.slot.capitalize()} digest · {d.day.isoformat()}"


def filename(d):
    return f"digest-{d.day.isoformat()}-{d.slot}"


def _md(value):
    return re.sub(r"([\\*_`\[\]#])", r"\\\1", escape(value, quote=False))


def _links(event, md=False):
    links = []
    for item in event.sources:
        if urlsplit(item.url).scheme not in ("http", "https"):
            continue
        if md:
            url = quote(item.url, safe="/:?=%&+#,;@")
            links.append(f"[{_md(item.outlet)}]({url})")
        else:
            links.append(f'<a href="{escape(item.url)}">{escape(item.outlet)}</a>')
    return "Sources: " + " · ".join(links)


def _heading(event):
    return ("Update · " if event.update else "") + event.headline


def _label(section, event):
    if section.topic.subtopics and event:
        return event.subtopic or "General developments"
    return ""


def _counts(event):
    return f"{event.coverage or len(event.sources)} outlets covering · {len(event.sources)} sources reviewed"


def telegram_messages(d):
    messages = []
    current = ""
    for section in d.sections:
        if not section.topic.telegram:
            continue
        header = f"<b>{escape(section.topic.name)}</b>"
        for index, event in enumerate(section.events or [None]):
            label = _label(section, event)
            group = f"<i>{escape(label)}</i>\n" if label else ""
            changed = index == 0 or label != _label(section, section.events[index-1])
            block = QUIET
            if event:
                block = (f"<b>{escape(_heading(event))}</b>\n{escape(event.brief)}"
                         f"\n{_counts(event)}\n{_links(event)}")
            prefix = f"<b>{escape(title(d))}</b>\n\n" if not current else ""
            addition = prefix + (header + "\n" if index == 0 else "") + (group if changed else "") + block
            candidate = (current + "\n\n" + addition).strip()
            if len(candidate.encode('utf-16-le')) > 8192 and current:
                messages.append(current)
                candidate = header + "\n" + group + block
            if len(candidate.encode("utf-16-le")) > 8192:
                raise ValueError("Telegram event too long")
            current = candidate
    if current:
        messages.append(current)
    return messages


def markdown(d):
    parts = ["# " + title(d)]
    for section in d.sections:
        if not section.topic.email:
            continue
        parts.append("## " + _md(section.topic.name))
        if not section.events:
            parts.append(QUIET)
        last = ""
        for event in section.events:
            label = _label(section, event)
            if label and label != last:
                parts.append("### " + _md(label))
            last = label
            parts.extend([("#### " if label else "### ") + _md(_heading(event)), _md(event.detail),
                          "*" + _counts(event) + "*", _links(event, True)])
    return "\n\n".join(parts) + "\n"


def email_html(d):
    parts = ['<!doctype html><html><head><meta charset="utf-8"></head>',
             '<body style="margin:24px auto;padding:0 18px;max-width:660px;'
             'font:17px/1.55 Georgia,serif;color:#192d36">',
             f'<h1 style="font-size:26px">{escape(title(d))}</h1>']
    for section in d.sections:
        if not section.topic.email:
            continue
        parts.append('<h2 style="color:#10665d;border-top:2px solid;padding-top:12px">'
                     + escape(section.topic.name) + '</h2>')
        if not section.events:
            parts.append(f"<p>{QUIET}</p>")
        last = ""
        for event in section.events:
            label = _label(section, event)
            if label and label != last:
                parts.append(f'<h3 style="color:#10665d;font: bold 16px Arial">{escape(label)}</h3>')
            last = label
            parts.append(f'<h4 style="font-size:19px;margin-bottom:6px">{escape(_heading(event))}</h4>')
            parts.extend(f"<p>{escape(p)}</p>" for p in event.detail.split("\n\n"))
            parts.append(f'<small>{_counts(event)}</small>')
            parts.append(f'<p style="font:14px/1.6 Arial,sans-serif">{_links(event)}</p>')
    return "\n".join(parts + ["</body></html>"])


def preview(store, ai, slot, folder):
    from datetime import UTC, datetime
    from .pipeline import build

    digest = build(store, ai, slot, datetime.now(UTC))
    for suffix, content in [(".md", markdown(digest)), (".html", email_html(digest)),
                            ("-telegram.txt", "\n\n".join(telegram_messages(digest)))]:
        path = folder / (filename(digest) + suffix)
        path.write_text(content, encoding="utf-8")
        print(path)
    for problem in dict.fromkeys(digest.problems):
        print(problem)
