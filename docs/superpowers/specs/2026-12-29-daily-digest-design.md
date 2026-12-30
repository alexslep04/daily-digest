# Daily Digest: design

Date: 2026-12-29. Status: approved with December 30 revisions.
Items marked **(call)** were chosen by the designer, not stated by the owner.

## Intent

One person wants to keep up with a changing set of interests (AI models and papers, US government, the Ukraine war, anything else) without watching feeds. They describe topics in plain words. Each morning and night an app reads many sources, merges the coverage, and sends a short summary to Telegram and a deeper one by email.

## Goals

- Any topic works, not only ones with a hand-picked source.
- Topics and every other setting can be changed in seconds, from a settings page or by texting a bot.
- Each event appears once, as a summary combined from several sources, with source links underneath.
- Runs unattended on the owner's Raspberry Pi.
- The owner chooses the AI: their ChatGPT plan or a local model.

## Non-goals for the first version

Instant alerts, SMS, Twitter/X, multiple users, public hosting, a browsable archive.

## Anti-goals

- A wall of headlines, or the same story repeated.
- Invented facts, numbers or benchmarks.
- A digest that silently fails to arrive.
- Secrets, topics or email addresses in the public repo.

## Approaches considered

1. **One self-contained app on the Pi (picked by the owner).** No hosting bill and one thing to run. The Pi must stay on, and the settings page needs Tailscale away from home.
2. **Cloud-hosted.** Reachable anywhere, but several services to connect, possible monthly cost, and more work to move to the Pi.
3. **Topics file on GitHub, run on a schedule.** Quickest, but no settings page and topics would be public.

## What the owner sees

### Settings page

- **Topics:** name; a plain-words note that acts as the filter; Morning and Night checkboxes; Email and Telegram checkboxes; pause; delete. The sources chosen for a topic are shown and can be edited.
- **Schedule:** the owner can change the morning time, night time and time zone whenever they like. A change applies from the next digest, without a restart. They start at 7:00 and 20:00 in the Pi's time zone **(call)**.
- **AI:** connect ChatGPT or enter a local model's address; pick a model; Test button.
- **Delivery:** email settings and both Telegram bots, each with a Test button.
- **Status:** last run per digest, any errors, and "Send a digest now", which counts as a real digest, so its events are not repeated in the next one **(call)**.

The page has one owner password **(call)**. It is reachable on home wifi and, optionally, through Tailscale. It is never exposed to the public internet.

### Telegram: two bots, two chats

- **News bot** only sends digests, plus failure notices.
- **Editor bot** can change everything the settings page can: topics and their sources, digest times and time zone, AI connection and model, email and Telegram delivery, and the page password. It can also show status, run the Test buttons and send a digest now. The owner writes normally: "add Ukraine war, major developments only", "move the morning digest to 8:30", "send US government only at night", "use my local model". It replies with the exact change and Confirm / Cancel buttons, and nothing changes until Confirm.
- **Passwords and keys by text (call):** the owner sends `/secret` and picks which one to change. The app takes the next message directly, never passes it to the AI, deletes it from the chat, and confirms without repeating it. A new bot token or email password is tested before it replaces the old one, so a typo cannot lock the owner out.
- **One exception:** signing in to ChatGPT needs a browser, so the bot can show its status or disconnect it but cannot complete sign-in. First-time setup, before the bot is linked, also happens on the page.
- `/topics`, `/pause <name>`, `/resume <name>`, `/times`, `/ai`, `/status` and `/secret` work without the AI, so basic control, including switching to another AI connection, survives an AI outage.
- Both bots are created once with Telegram's BotFather. The owner links each by sending it a one-time code shown on the settings page. After that, messages from any other account are ignored.
- The app fetches messages from Telegram itself, so the Pi needs no open port. Both bots run inside the same app.

The settings page and the editor bot use the same code to check and save settings, so they cannot drift apart. A new setting must be added to both.

### Telegram digest (brief)

Grouped by topic. One sentence per event, then `Sources: Reuters · AP · White House` with each name linked. A topic with nothing new says "Nothing major since the last digest." Digests over Telegram's message size limit are split between events.

### Email digest (in depth)

The same events in the same order. One concise, neutral paragraph per event covering what happened, background, why it matters, where sources disagree, then sources. The full digest is the formatted body, and the same content is attached as `digest-YYYY-MM-DD-morning.md` (or `-night.md`).

## Topics and coverage (December 30 revision)

Each topic has a name, an overall interest, optional plain-language subtopics, and shared schedule and delivery choices. Search the overall interest independently every time, then search and discover feeds for each subtopic in its parent context. Keep specific search terms, names and constraints. Search providers receive queries and the configured AI receives the interest. Keep the settings and all generated content outside the repository.

Use relevance as a filter. Rank matching events by distinct outlets reporting, breaking ties by outlets first reporting within three hours. Counts are estimates from the retrieved sample. Headlines may signal coverage. Only verified, readable articles supply evidence. Display the coverage and reviewed-source counts separately.

Keep up to five general developments and three per subtopic. Aim for five to eight total on busy days, preserving general news and allowing one per active subtopic even if that exceeds eight. Never pad a quiet day. Show general developments first, then nonempty subtopics in owner order. Deduplicate across the entire digest. Show one quiet line when the whole topic is empty.

## How a digest is made

1. **Collect.** For each topic due in this digest, fetch its sources for the period since that topic's last successful digest. The first run looks back 24 hours; the maximum is 72 hours **(call)**. Topics share downloads.
2. **Trim.** Remove duplicate links and near-identical titles within each outlet. Keep the newest 80 items per topic **(call)**.
3. **Choose.** The AI receives titles and previews plus the topic note. It groups items about the same event and shortlists up to eight candidates per search, prioritizing substantive developments with broad recent coverage. Apply the flexible limits above. Fewer is fine, and none is a valid answer.
4. **Read.** Search again for specific events when needed. Require full articles from at least three distinct outlets and aim for five. Exclude copied reports, teasers and unrelated pages.
5. **Write.** The AI writes the brief and in-depth versions together from that text only, so the two agree.
6. **Check.** Source links come from collected items, never from AI-written text. A reply in the wrong shape is retried once.
7. **Send and record.** Remember each event for 14 days. A later digest repeats an event only if something new happened, and says what changed.

Writing rules: use only the supplied text; attribute claims; state disagreement. Benchmarks appear only when a source reports them, labelled as the company's own or independent. Lead with the event, its context and impact. Avoid centering the story on quotes. Headlines and previews are for discovery only.

## Sources

**There is no fixed list of sources.** The app finds outlets for each topic, so basketball gets sports outlets and Ukraine gets Ukrainian and international ones. An outlet found for one topic is not used for another unless it fits.

How a topic gets its sources:

1. When a topic is added, the AI writes two to four search phrases and names outlets and official sites that cover it.
2. Every digest searches the wider news (Google News and Bing News) with those phrases. This always runs, whatever outlets were found earlier.
3. For outlets that keep appearing in the results, and those the AI named, the app looks for the outlet's own feed and tests whether its articles are readable. Working ones are added to that topic. Ones that stop working or stop being relevant are dropped.
4. When a search result gives only a headline, the app looks for the same story in that outlet's feed to get the full article. If it cannot find the full text, the item cannot be cited or used to write the summary.
5. Specialist sources, such as Hugging Face and arXiv for AI or the Federal Register for US government, are used only for topics they fit.

The owner can see, add, remove or block a topic's sources, but never has to. No outlet may supply more than about a third of the items considered, when others are available **(call)**. The app does not bypass paywalls or blocks.

Tested from the owner's PC on 2026-12-29 with topics nobody had prepared for:

| Topic | Outlets found in one day | Of the 12 most frequent |
|---|---|---|
| NBA basketball | 51 | 7 had a feed with readable articles, found automatically |
| Formula 1 | 22 | 3 did |

The rest had no feed the test could find or blocked the app, so they supply headlines only. One test of Bing News gave direct article links, but many led to MSN pages with no readable text. Google News links do not lead to the article, which is why step 4 exists.

**Examples only, not a list the app is limited to.** Feeds that gave a full article when tested: BBC, Guardian, Kyiv Independent, TechCrunch, Ars Technica, White House, Hugging Face blog. Politico and the New York Times refused, so they supply headlines and previews.

## AI connection

All AI use goes through one small internal interface: instructions and data in, checked JSON out. Two connections ship:

1. **ChatGPT plan, using OpenAI's "Sign in with ChatGPT".** Written fresh for this repo from OpenAI's public documentation; no code is copied from other projects. It covers sign-in, an encrypted saved session, token refresh, the model list and streamed replies. It uses the ChatGPT plan's limits, not API billing.
2. **Local model, or any service with an OpenAI-compatible API.** The owner enters an address, a model name and an optional key. This covers Ollama and LM Studio.

There is no automatic switch between them **(call)**: a failure is reported, not hidden.

Known limits:

- The owner has signed in this way in another project, where sign-in, saved sessions and the model list worked. A complete reply was never confirmed there because the account hit its five-hour limit. Confirm this first.
- OpenAI documents plan use for "personal projects that run locally" and for open-source apps on a self-hosted VM. It does not mention a Raspberry Pi or scheduled runs. The owner should accept this uncertainty; the local connection is the fallback.
- Sign-in returns to `127.0.0.1` on the computer running the browser. For the Pi, a setup command opens an SSH tunnel from the owner's PC so the return reaches the Pi. The Pi then holds its own session, and no token file is copied.
- Plus plans share a five-hour limit across apps. A run hitting it retries later (see Failures).
- A Pi is likely too weak for a useful local model. A local model would normally run on the owner's PC, which must be on at digest times.

## When things fail

- A source fails: skip it and note it on the status page.
- The AI fails or is over its limit: retry after 15, 60 and 180 minutes, then send a notice through the news bot and let the next digest cover the period. For a ChatGPT limit, wait for the reset time instead when OpenAI supplies one.
- One delivery channel fails: the other still goes out. Retry only the failed one with the same content.
- The Pi was off at digest time: on startup, send the missed digest if it is under four hours late **(call)**; otherwise the next one covers the period.
- The Pi or home internet is down: nothing can be sent until it returns, and then the app reports what was missed.
- A restart mid-run never sends the same digest twice on a channel that already confirmed it.

## Security

- The repo is public. Secrets, topics, addresses and the database live in a data folder outside the repo.
- Article text is untrusted. It is passed to the AI as data; the summarising AI has no tools and cannot change settings. Only confirmed messages from the owner in the editor bot's chat can.
- Fetching refuses private and local network addresses, limits size and time, and strips HTML. The local AI address is a separate, owner-entered setting.
- Text is escaped before it goes into email, Telegram or the settings page.

## How it is built (calls)

- Python 3.12+, FastAPI, SQLite, server-rendered pages with little JavaScript.
- One process holds the page, scheduler and both bots. Run directly on Windows for development, and with Docker Compose on the Pi (64-bit OS), restarting on boot.
- Email goes out by SMTP. A Gmail account with an app password is the documented setup.
- Assumed target: a Raspberry Pi 5 with 4 GB.

## What the owner sets up

1. **Telegram, about the same steps twice:** in Telegram, message `@BotFather`, send `/newbot`, choose a name and a username ending in "bot", and copy the token it returns. Do this for the news bot and the editor bot.
2. Paste both tokens into the settings page, then send each bot the one-time code the page shows. This is needed because a bot cannot message someone first.
3. **Email:** a Gmail account with 2-step verification and an app password, entered on the settings page.
4. **AI:** sign in to ChatGPT from the settings page, or enter a local model's address.
5. **Later, the Pi:** 64-bit Raspberry Pi OS, Docker and SSH access.

## Build order

1. Prove the risky parts: one complete ChatGPT reply, and readable text for real topics. If ChatGPT does not work, continue with the OpenAI-compatible connection.
2. Produce a digest from the command line, saved as a file.
3. Email and the news bot, then schedule and failure handling.
4. Settings page.
5. Editor bot, covering every setting.
6. Move to the Pi, including sign-in there.

## Done when

- The three example topics, plus one unplanned topic such as basketball, produce useful morning and night digests for a week from the Pi, with none missed silently.
- Every setting on the page, including digest times, can also be changed from the editor bot, except ChatGPT sign-in.
- Both AI connections pass the Test button and can produce a digest.
- Automated tests cover grouping, repeat handling, retries, formatting and bot permissions, using saved articles and a fake AI.

## Left to the builder

Database layout, page styling, prompt wording, and text-extraction and scheduling libraries.
