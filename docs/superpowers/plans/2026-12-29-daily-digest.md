# Daily Digest Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A self-hosted app that sends a morning and night news digest on owner-chosen topics by Telegram and email.

**Architecture:** One Python process runs the settings page, the scheduler and two Telegram bots over one SQLite file. A pipeline collects, groups, reads and summarises news through a single AI interface. The page and the editor bot change settings only through one shared function.

**Tech Stack:** Python 3.12+, FastAPI, Jinja2, SQLite, httpx, pydantic, feedparser, trafilatura, cryptography, PyJWT, tzdata, pytest.

**Spec:** `docs/superpowers/specs/2026-12-29-daily-digest-design.md`

## Global Constraints

- The repo is public: no secrets, topics, addresses or databases in it. Runtime data lives in `DIGEST_DATA_DIR`, default `~/.daily-digest`.
- ChatGPT sign-in is written fresh from OpenAI's public docs. Copy no code from other projects and name none.
- No fixed source list. No feed address is hard-coded except the search and specialist sources in Task 3.
- Source links come from collected items, never from AI text.
- Defaults: 07:00, 20:00, host time zone; first run looks back 24 h, maximum 72 h; 80 items per topic; up to 5 general events and 3 per subtopic, aiming for 5-8 total; 3 to 5 distinct outlets with full articles per event; events remembered 14 days.
- Works on Windows and 64-bit Raspberry Pi OS.
- Tests use saved data and a fake AI, and never touch the network. Live checks are separate commands.

## Review Focus

1. The same story fits two topics: it appears once, under the first topic in the owner's order (Task 4).
2. Headlines containing `&`, `<` or quotes: shown literally and never break a Telegram message or email (Task 5).
3. A feed item with no date: considered once, not in every digest (Task 4).
4. A clock change or changed digest time: neither skips a digest nor sends one twice (Task 6).
5. Confirm tapped twice, or after the setting has changed since: applied once, or refused with an explanation (Task 8).

## Files

| File | Responsibility |
|---|---|
| `digest/store.py` | SQLite, encrypted secrets, run and event history |
| `digest/settings.py` | Setting models and the shared change function |
| `digest/ai.py`, `digest/chatgpt.py` | AI interface, compatible-API connection; ChatGPT sign-in |
| `digest/fetch.py`, `digest/sources.py` | Safe downloads and text; search and discovery |
| `digest/pipeline.py` | Collect to written digest |
| `digest/render.py`, `digest/deliver.py` | Formats; email and Telegram sending |
| `digest/scheduler.py` | When to run, retry and catch up |
| `digest/web.py`, `digest/templates/` | Settings page |
| `digest/editor.py` | Editor bot |
| `digest/__main__.py` | Commands |

---

### Task 1: Settings and storage

**Files:** Create `pyproject.toml`, `digest/__init__.py`, `digest/store.py`, `digest/settings.py`; Test `tests/test_settings.py`

**Interfaces:**
- Produces:
  - `Topic(id: int, name: str, note: str, morning: bool, night: bool, email: bool, telegram: bool, paused: bool, phrases: list[str], sources: list[Source])`
  - `Source(name: str, feed_url: str, origin: Literal['found','owner'], blocked: bool)`
  - `Settings(topics, morning: time, night: time, timezone: str, ai: AIConfig, email: EmailConfig, version: int)`
  - `AIConfig(kind: Literal['chatgpt','compatible'], base_url: str, model: str)`; `EmailConfig(host='smtp.gmail.com', port=587, username, to)`
  - `Change(action: str, target: str | None, values: dict)`
  - `apply_change(store: Store, change: Change, expected_version: int | None = None) -> Settings`; raises `InvalidChange` or `StaleChange`
  - `describe(settings: Settings, change: Change) -> str`
  - `Store(data_dir: Path)` with `load()`, `save(settings)`, `get_secret(name)`, `set_secret(name, value)`

Actions: `add_topic`, `edit_topic`, `delete_topic`, `add_source`, `remove_source`, `block_source`, `set_schedule`, `set_ai`, `set_email`. Pause is `edit_topic` with `paused`. Secret names: `email_password`, `ai_key`, `news_token`, `editor_token`, `page_password` (stored hashed with scrypt), `chatgpt_session`.

- [x] **Step 1: Write failing tests**

```python
def test_defaults(store):
    s = store.load()
    assert (s.morning, s.night, s.topics) == (time(7), time(20), [])

def test_change_times(store):
    s = apply_change(store, Change('set_schedule', None, {'morning': '08:30'}))
    assert (s.morning, s.night) == (time(8, 30), time(20))

def test_bad_values_change_nothing(store):
    for v in ({'morning': '25:00'}, {'timezone': 'Mars/Base'}, {'morning': '20:00'}):
        with pytest.raises(InvalidChange):
            apply_change(store, Change('set_schedule', None, v))
    assert store.load().morning == time(7)

def test_topic_names_match_ignoring_case_and_must_be_unique(store): ...
    # add 'Ukraine war'; editing 'ukraine WAR' works; adding it again raises InvalidChange

def test_stale_version_refused(store): ...
    # apply_change(..., expected_version=old) raises StaleChange

def test_secret_not_readable_in_database_file(store):
    store.set_secret('ai_key', 'hunter2secret')
    assert b'hunter2secret' not in store.db_path.read_bytes()
```

- [x] **Step 2:** Run `pytest tests/test_settings.py -v`. Expected: FAIL on import.
- [x] **Step 3:** Implement. Settings are one versioned JSON row. Secrets are encrypted with Fernet using a key file in the data folder, created with owner-only permissions. SQLite uses WAL mode.
- [x] **Step 4:** Run the same tests. Expected: PASS.
- [x] **Step 5:** Commit `Add settings and storage`.

### Task 2: AI connections, and proof that ChatGPT replies

**Files:** Create `digest/ai.py`, `digest/chatgpt.py`, `digest/__main__.py`; Test `tests/test_ai.py`, `tests/test_chatgpt.py`

**Interfaces:**
- Consumes: `Store`, `AIConfig`
- Produces:
  - `class AI(Protocol): def complete(self, instructions: str, data: str) -> str`
  - `ask_json(ai: AI, instructions: str, data: dict, model: type[T]) -> T` for a pydantic model `T`
  - `AIError(kind, retry_at: datetime | None)`, kind in `disconnected | limit | timeout | invalid | unavailable`
  - `connect(store: Store) -> AI`
  - `ChatGPT(store).login_url() -> str`, `.finish(callback_url: str)`, `.models() -> list[str]`, `.disconnect()`

ChatGPT values, from OpenAI's docs (recheck [sign-in](https://developers.openai.com/siwc/token-sharing-open-source/sign-in) and [models and inference](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference) before coding):
- Endpoints come from `https://auth.openai.com/.well-known/openid-configuration`. First sign-in uses client `dynamic_agent_client`, `agent_name_hint` "Daily Digest" and a saved `ext_agent_host_id`; keep the issued client ID for later.
- Callback `http://127.0.0.1:1455/auth/callback`, listening before the browser opens. PKCE S256, with state and nonce checked and the ID token verified.
- Scopes `openid profile email offline_access resource.invoke chatgpt.tokens.use.direct`; resource `https://api.openai.com/v1`.
- Refresh tokens change on every use: one refresh at a time, saved before the new access token is used.
- Replies: `POST /v1/responses` with `store: false`, `stream: true`, and `instructions`. Complete only on `response.completed`. Do not send `temperature` or `max_output_tokens`.

- [x] **Step 1: Write failing tests**, using httpx mock transports:

```python
def test_ask_json_retries_once_then_fails():
    ai = FakeAI(['nonsense', 'still nonsense'])
    with pytest.raises(AIError) as e: ask_json(ai, 'x', {}, Pick)
    assert e.value.kind == 'invalid' and ai.calls == 2

def test_compatible_posts_to_chat_completions(): ...   # base_url + '/chat/completions', key optional
def test_wrong_state_rejected(): ...                   # finish() raises, nothing saved
def test_stream_cut_off_is_not_a_reply(): ...          # no response.completed -> AIError('timeout')
def test_two_threads_refresh_once(): ...               # expired token, 2 callers, 1 refresh request
def test_429_reports_limit_and_reset_time(): ...       # kind 'limit'; retry_at from Retry-After when present
```

- [x] **Step 2:** Run `pytest tests/test_ai.py tests/test_chatgpt.py -v`. Expected: FAIL.
- [x] **Step 3:** Implement, plus commands `python -m digest login` and `python -m digest ask "Reply with OK"`.
- [x] **Step 4:** Run the tests. Expected: PASS.
- [x] **Step 5: Live check with the owner.** They run `login`, approve in the browser, then run `ask`. Expected: `OK`. If plan access is refused, tell the owner and continue with the compatible connection.
- [x] **Step 6:** Commit `Add AI connections`.

### Task 3: Finding and reading sources

**Files:** Create `digest/fetch.py`, `digest/sources.py`; Test `tests/test_fetch.py`, `tests/test_sources.py`, `tests/data/`

**Interfaces:**
- Consumes: `Topic`, `Source`, `ask_json`
- Produces:
  - `Item(title, url, outlet, outlet_url, published: datetime | None, preview, readable: bool)`
  - `get(url: str) -> bytes`, raising `FetchError`; `article_text(url: str) -> str | None`
  - `plan_topic(ai, topic) -> TopicPlan(phrases: list[str], sites: list[str], specialists: list[str])`
  - `discover_feed(site_url: str) -> str | None`
  - `collect(topic, since: datetime) -> tuple[list[Item], list[str]]` (items, problems)
  - `refresh_sources(topic, items) -> list[Source]`

Rules:
- `get`: http/https only; 15 s and 3 MB limits; at most 5 redirects; every hop's address must be public.
- `article_text`: trafilatura; under 100 words counts as unreadable.
- Searches on every run: `https://news.google.com/rss/search?q=<phrase> when:<n>d&hl=en-US&gl=US&ceid=US:en` and `https://www.bing.com/news/search?q=<phrase>&format=rss`. Bing's real link is in its `url` parameter.
- `discover_feed`: the home page's `application/rss+xml` links except comment feeds, then `/feed/`, then `/rss`; keep the first with a readable article.
- `refresh_sources`: consider outlets appearing at least twice, up to 12 per run. Drop a found source after 5 failed runs or 14 days with nothing chosen. Never touch owner-added ones or re-add blocked ones.
- A Google item takes the direct link of the outlet-feed item whose normalised title matches at 0.9 or more (`difflib`).
- Specialists: `huggingface_models`, `huggingface_papers`, `arxiv`, `hacker_news`, `federal_register`. Used only when `plan_topic` names them.
- Download at most 8 at once, and 2 per site.

- [x] **Step 1: Write failing tests**

```python
@pytest.mark.parametrize('u', ['http://127.0.0.1/', 'http://192.168.1.1/', 'http://[::1]/', 'file:///etc/passwd'])
def test_private_addresses_refused(u):
    with pytest.raises(FetchError): get(u)

def test_redirect_to_private_address_refused(): ...
def test_basketball_uses_only_what_it_found(net):
    items, _ = collect(basketball, since)
    assert {i.outlet for i in items} == {'Yahoo Sports', 'NBA.com'}   # nothing from other topics
def test_search_runs_even_when_topic_has_sources(net): ...
def test_google_item_gets_direct_link_from_outlet_feed(net): ...
def test_one_broken_feed_is_reported_not_fatal(net): ...
def test_blocked_source_never_returns(net): ...
```

- [x] **Step 2:** Run `pytest tests/test_fetch.py tests/test_sources.py -v`. Expected: FAIL.
- [x] **Step 3:** Implement.
- [x] **Step 4:** Run the tests. Expected: PASS.
- [x] **Step 5: Live check:** `python -m digest sources "NBA basketball"` prints outlets, chosen feeds and readable counts. Expected: at least 3 readable outlets. Repeat for Ukraine and AI models.
- [x] **Step 6:** Commit `Find and read sources for any topic`.

### Task 4: Making the digest

**Files:** Create `digest/pipeline.py`; Modify `digest/store.py`; Test `tests/test_pipeline.py`

**Interfaces:**
- Consumes: `collect`, `article_text`, `ask_json`
- Produces:
  - `Event(headline, brief, detail, sources: list[Item], update: bool)`
  - `Digest(slot: Literal['morning','night'], day: date, sections: list[Section], problems: list[str])`; `Section(topic: Topic, events: list[Event])`
  - `build(store, ai, slot, now: datetime) -> Digest`
  - `Store.remember(digest)`, `Store.recent_events(topic_id)`, `Store.seen(url) -> bool`

Method: trim to 80 with no outlet above a third when others exist; the AI picks events by item number; rank major developments by breadth of recent coverage and search again when needed. Require 3 distinct outlets with full articles and aim for 5. The AI writes `brief` (one sentence) and `detail` (one compact paragraph) in one reply. Recent events are supplied so it can skip repeats or set `update` and say what changed. Apply the owner's December 30 editorial feedback to the writing instructions. Article text is passed as labelled data.

- [x] **Step 1: Write failing tests** with a fake AI:

```python
def test_quiet_topic_has_empty_section(): ...
def test_general_and_subtopic_limits(): ...
def test_unknown_item_numbers_ignored(): ...            # AI returns item 999: no crash, no made-up link
def test_same_story_in_two_topics_appears_once(): ...   # first topic keeps it
def test_undated_item_considered_once(): ...            # second build does not offer it to the AI
def test_repeat_skipped_and_update_marked(): ...
def test_one_outlet_cannot_fill_the_list(): ...
def test_lookback_is_24h_first_then_since_last_capped_at_72h(): ...
def test_headline_only_event_is_excluded(): ...
```

- [x] **Step 2:** Run `pytest tests/test_pipeline.py -v`. Expected: FAIL.
- [x] **Step 3:** Implement. `remember` runs only after a delivery succeeds (Task 6).
- [x] **Step 4:** Run the tests. Expected: PASS.
- [x] **Step 5:** Commit `Build digests`.

### Task 5: Formats and delivery

**Files:** Create `digest/render.py`, `digest/deliver.py`; Test `tests/test_render.py`, `tests/test_deliver.py`

**Interfaces:**
- Consumes: `Digest`, `EmailConfig`, `Store`
- Produces: `telegram_messages(d) -> list[str]`, `markdown(d) -> str`, `email_html(d) -> str`, `send_email(store, d)`, `send_telegram(store, d, start_at=0) -> int`, `Bot(token).call(method, **params) -> dict`, `DeliveryError`

- [x] **Step 1: Write failing tests**

```python
def test_telegram_escapes_headlines():
    assert 'AT&amp;T &lt;b&gt;' in telegram_messages(digest(brief='AT&T <b>'))[0]
def test_messages_split_between_events_under_4096(): ...
def test_quiet_topic_line(): ...            # 'Nothing major since the last digest.'
def test_each_channel_only_gets_its_topics(): ...
def test_attachment_name_and_content(): ... # digest-2026-12-29-morning.md equals markdown(d)
def test_script_in_article_is_not_html_in_email(): ...
def test_token_never_in_error_text(): ...
```

- [x] **Step 2:** Run `pytest tests/test_render.py tests/test_deliver.py -v`. Expected: FAIL.
- [x] **Step 3:** Implement. Telegram uses HTML mode with link previews off; `start_at` resumes a partly sent digest. Email uses `smtplib` with STARTTLS. Add `python -m digest preview morning`, which saves both formats to the data folder without sending.
- [x] **Step 4:** Run the tests. Expected: PASS.
- [x] **Step 5: Live check:** run `preview` with the three example topics and show the owner the result before going on. Their reaction decides prompt changes.
- [x] **Step 6:** Commit `Format and send digests`.

### Approved topic refinements (December 30)

- [x] Test independent searches, deduplication, flexible selection, breadth and three-hour velocity.
- [x] Add cached subtopic searches, parent-level delivery, nested headings and coverage counts.
- [x] Check a live preview using temporary interests.
- [x] Commit topic refinements locally.
- [ ] Task 7 and 8 both expose the overall interest and optional subtopic list via shared topic changes.

### Task 6: Schedule and failures

**Files:** Create `digest/scheduler.py`; Modify `digest/store.py`; Test `tests/test_scheduler.py`

**Interfaces:**
- Consumes: `build`, `send_email`, `send_telegram`, `Store`
- Produces: `due(settings, runs, now) -> Slot | None`, `run(store, slot, now)`, `Scheduler(store).start()/.stop()`, `send_now(store)`

- [x] **Step 1: Write failing tests** with a fixed clock:

```python
def test_due_once_per_slot_per_day(): ...
def test_new_time_applies_without_restart(): ...
def test_moving_time_later_after_sending_does_not_resend(): ...
def test_clock_changes_send_exactly_once(): ...        # both US change dates, digest set to 02:30
def test_missed_by_3h59_sends_and_by_4h01_skips(): ...
def test_ai_retries_at_15_60_180_minutes_then_notifies(): ...
def test_known_limit_reset_time_used_instead(): ...
def test_failed_email_retried_without_resending_telegram(): ...
def test_restart_mid_send_resumes(): ...
def test_no_topics_sends_nothing(): ...
```

- [x] **Step 2:** Run `pytest tests/test_scheduler.py -v`. Expected: FAIL.
- [x] **Step 3:** Implement as one thread checking every 30 seconds. The finished digest is saved before sending, with progress per channel.
- [x] **Step 4:** Run the tests. Expected: PASS.
- [x] **Step 5:** Commit `Schedule digests and handle failures`.

### Task 7: Settings page

**Files:** Create `digest/web.py`, `digest/templates/`; Modify `digest/__main__.py`; Test `tests/test_web.py`

**Interfaces:**
- Consumes: `apply_change`, `ChatGPT`, `connect`, `send_now`, `Bot`
- Produces: `create_app(store) -> FastAPI`; `link_code(bot: Literal['news','editor']) -> str`; command `python -m digest serve`

Pages: Topics, Schedule, AI, Delivery, Status, as in the spec. Port 8000. First visit requires a setup code printed in the console, then sets the password.

- [ ] **Step 1: Write failing tests**

```python
def test_every_page_needs_login(): ...
def test_first_visit_needs_setup_code(): ...
def test_five_wrong_passwords_wait_a_minute(): ...
def test_form_without_csrf_token_refused(): ...
def test_add_topic_and_change_times(): ...
def test_saved_secrets_never_shown(): ...
def test_link_code_works_once_and_expires_after_10_minutes(): ...
```

- [ ] **Step 2:** Run `pytest tests/test_web.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement with server-rendered pages that work at phone width.
- [ ] **Step 4:** Run the tests. Expected: PASS. Then open the page and add a topic by hand.
- [ ] **Step 5:** Commit `Add settings page`.

### Task 8: Editor bot

**Files:** Create `digest/editor.py`; Modify `digest/__main__.py`; Test `tests/test_editor.py`

**Interfaces:**
- Consumes: `apply_change`, `describe`, `ask_json`, `Bot`, `link_code`, `send_now`
- Produces: `Editor(store, ai_factory, bot).handle(update: dict)`, `Editor.start()/.stop()`

Flow: message, AI turns it into `Change` objects or a question, `describe` text with Confirm and Cancel, then `apply_change` with the version seen. `/topics /pause /resume /times /ai /status /secret` avoid the AI; `/times 8:30 20:00` and `/ai local` also change settings after Confirm. The AI also recognises requests to test a connection, send now, or disconnect ChatGPT.

- [ ] **Step 1: Write failing tests**

```python
def test_strangers_ignored(): ...
def test_nothing_changes_before_confirm(): ...
def test_confirm_twice_applies_once(): ...
def test_confirm_after_setting_changed_is_refused(): ...
def test_every_action_reachable():
    assert set(EDITOR_ACTIONS) == set(settings.ACTIONS)
def test_commands_work_when_ai_is_down(): ...
def test_secret_skips_ai_is_deleted_and_not_repeated(): ...
def test_bad_new_token_keeps_old_one(): ...
def test_unclear_request_asks_instead_of_guessing(): ...
```

- [ ] **Step 2:** Run `pytest tests/test_editor.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement with `getUpdates` long polling. A pending change expires after 10 minutes, as does `/secret` waiting for its next message.
- [ ] **Step 4:** Run the tests. Expected: PASS. Then text the real bot "move the morning digest to 8:30" and check the page.
- [ ] **Step 5:** Commit `Add editor bot`.

### Task 9: Raspberry Pi and instructions

**Files:** Create `Dockerfile`, `compose.yaml`, `.dockerignore`, `scripts/pi-login.ps1`; Modify `README.md`

- [ ] **Step 1:** Write a `python:3.12-slim` image running as a non-root user, with a named data volume, `restart: unless-stopped` and a health check. Publish 8000 on the home network, and 1455 on the Pi's `127.0.0.1` only. Inside the container the callback listener binds `0.0.0.0` by an environment variable set in `compose.yaml`.
- [ ] **Step 2:** `pi-login.ps1 <user@pi>` runs `ssh -L 1455:127.0.0.1:1455` and starts sign-in on the Pi, so the browser's return reaches it.
- [ ] **Step 3:** README: what it does, the owner setup steps from the spec, Windows and Pi install, updating, backup, optional Tailscale.
- [ ] **Step 4:** On the PC, `docker compose up -d --build`, then `docker compose ps`. Expected: `healthy`; topics survive `docker compose restart`.
- [ ] **Step 5: With the owner:** install on the Pi, sign in, send one digest, reboot, and confirm it returns by itself. Then begin the spec's one-week trial.
- [ ] **Step 6:** Commit `Add Raspberry Pi setup`.
