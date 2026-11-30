# NextBot Handoff

## Task Brief & Current Status
- **Goal**: Optimize and modernize NextBot (`@rbskbot`) — especially the LLM chat stack, free-tier model cascade & rate limiting, Telegram formatting/streaming, and core runtime hygiene — and add owner-only Gemini Web chat via `desk.lan` browser automation.
- **Status (2026-11-30)**: Implemented tiered AI response delivery (`func/chat/rich.py` + `func/chat/telegraph.py`) for both `/chat` and `/gemini` (`<details><summary>点击查看完整回复</summary>` for Rich Messages), added automatic `"Search Google"` internet-access enablement to `gemini_bridge` (`bridge/cdp.py`), verified live on `desk.lan` and `bot.lan`, passed all unit tests locally and in Docker, and deployed both `gemini-bridge` (`desk.lan`) and `rbsk` (`bot.lan`). Changes remain uncommitted in working tree per public-repo policy.
- **Next Step**: Review uncommitted changes when ready to commit/push, and test `/gemini` / `/chat` responses across medium text (quoted block), >2000-char / photo text (Telegraph), and tables/math (Rich Message `<details>`).

---

## Project Overview
- **Repo**: `https://github.com/KumaTea/NextBot` (public GitHub repo — **never run `git commit` or `git push` on the user's behalf**).
- **Bot**: Telegram bot `@rbskbot` (`version = '4.3.0'` in `common/info.py`), built on **Telethon** (`1.44+`).
- **Stack**:
  - Python `>=3.12` (managed locally with `uv`, `pyproject.toml` + `uv.lock`; Docker in cloud).
  - Telegram MTProto: `telethon>=1.42.0` + `cryptg>=0.5` (+ `uvloop` on POSIX).
  - LLM Chat: `openai>=2.6.1` (`AsyncClient`, `max_retries=0`) pointed at Gemini's OpenAI-compatible endpoint with a per-model free-tier rate limiter and automatic failover cascade (`gemini-4-hydrogen` → `gemini-flash-lite-latest`).
  - X/Twitter Mirror: `twifork>=2.3.5` (maintained fork of `twikit`, imported as `twikit`; optional at startup).
  - Companion AI Service (`ai/`): Standalone FastAPI service `nbai` (`nextbot-ai` v2.0.0) on `10.3.3.6:12001` for Whisper STT (OpenVINO on Intel DG1) and PP-OCRv6 + multimodal LLM vision (RapidOCR/OpenVINO on CPU).
  - Shared Submodule (`share/`): `https://github.com/KumaTea/bots-share` — shared auth gate (`@ensure_auth`), Telethon command regex helpers, remote blacklists/trusted-group loaders.

---

## Directory & Module Map

```text
NextBot/
├── main.py                  # Async entrypoint: uvloop (POSIX), bot.start, starting(), run_until_disconnected(), stopping() + aclose()
├── config.ini               # Gitignored runtime secrets & overrides (DO NOT commit or copy values)
├── pyproject.toml           # Bot dependencies (uv)
├── requirements.txt         # Mirror of bot deps for pip/Docker
├── update.sh                # Cloud deploy script: git pull + submodule update + restart Docker container `rbsk`
├── bot/
│   ├── session.py           # Initializes logging, ConfigParser(`config.ini`), `bot`, `gpt` (max_retries=0), `msg_store`, shared `aiohttp` session
│   ├── starting.py          # Creates data/temp dirs, resolve_self(), register_handlers(), msg_store.start_autosave(), x.sync.start()
│   ├── stopping.py          # Idempotent sync `stopping()` + async `aclose()` (closes shared aiohttp session & AsyncOpenAI client)
│   ├── store.py             # MsgStore: detached Message cache (`data/msg/msg.p`), off-loop async autosave (60s), 30m prune
│   └── tools.py             # get_message (cache+API), get_dialog (reply chain), gen_uuid, retry_on_flood (with functools.wraps)
├── common/
│   ├── info.py              # Constants: version, username, self_id, admin IDs, channel/X IDs, limits, default Gemini cascade models
│   └── data.py              # OS paths (Windows vs /home/kuma/bots/rbsk), regexes, `bot_commands`, `gpt_usage_file`, re-exports from share.data
├── handlers/
│   ├── register.py          # Wires all command handlers (`on_command`), catch-all group handler (`process_msg`), and callbacks
│   ├── functions.py         # Re-exports command callbacks for `register.py`
│   ├── messages.py          # Non-command group messages: reply-to-bot chat, `@rbskbot` mention chat, auto voice/video_note STT
│   └── callbacks.py         # Inline button router by prefix: `x_*` -> x.sync
├── func/
│   ├── ai.py                # HTTP client to `nbai` (`[ai] endpoint`) using shared `aiohttp` session: transcribe(), ocr(), recognize()
│   ├── ocr.py               # `/ocr` + shared `image_command()` helper (photo or image/* document, 4000-char clamp)
│   ├── cap.py               # `/cap` (multimodal LLM caption + local OCR via `ai.recognize`)
│   ├── voice.py             # Auto `react_voice` (<=60s) & `/transcribe`/`/stt` (<=30m, audio/video/voice/video_note)
│   ├── wiki.py              # `/wiki`: checks KumaPedia index (currently skipped at startup) then zh/en Wikipedia (shared session + 15s timeout)
│   ├── debugs.py            # `/restart`, `/reboot` (private chat, admin-only -> stopping() + sys.exit(0))
│   ├── gemini/              # Owner-only Gemini Web chat (`5273618487` in `-1001932978232`) via `desk.lan:12002`
│   │   ├── cmd.py, client.py, config.py, format.py, store.py
│   └── chat/
│       ├── cmd.py           # `/chat` (including `/chat <3..98>` context fetch via non-mutating `override_text`)
│       ├── core.py          # `chat_core`: smart hybrid delivery -> unified `deliver_ai_response()`
│       ├── format.py        # Zero-dep Markdown -> Telegram HTML converter (native `<blockquote expandable>` for reasoning) + fence-safe splitter
│       ├── rich.py          # Tiered AI delivery (HTML -> `<blockquote expandable>` -> Telegraph -> Telegram Rich Message `<details>`), MTProto `InputRichMessageMarkdown`, and `RichMessage` text extraction
│       └── telegraph.py     # Async Telegraph Instant View publisher (auto-cached account token in `data/telegraph/account.json`, Markdown -> Telegraph Nodes with `<pre>` table fallback)
├── gemini_bridge/           # Standalone FastAPI CDP bridge deployed to `desk.lan:/opt/gemini-bridge` (`10.3.4.2:12002`)
│   ├── bridge/              # `cdp.py` (per-tab CDP on :9222), `markdown.py`, `server.py`, `config.py`
│   ├── gemini-bridge.service
│   └── tests/test_markdown.py
├── gpt/
│   ├── limits.py            # `ModelSpec`, `load_model_chain()`, `RateLimiter` (per-user cooldown, per-model RPM & PT-midnight RPD persisted to `data/gpt/usage.json`, dynamic backoff)
│   ├── core.py              # `stream_chat()`: failover cascade, `reasoning_effort`, empty-choices guard, `_ThinkSplitter` for non-Gemini models
│   ├── tools.py             # `gen_thread()` (with `override_last_text`), boundary- & URL/code-safe `bot_to_gpt`/`gpt_to_bot`, `trim_command`
│   ├── data.py              # Clean `gpt_inst` (no `|SEP|` hack), `multiuser_inst`, `thinking_emojis`, `whisper_blacklist`, `voice_tag`
│   └── glossary.py          # Group slang / nickname bi-directional mapping
├── x/                       # Telegram Channel (@KumaSpace) -> X (@KumaTea0) Mirror
│   ├── config.py, sync.py, bundle.py, text.py, client.py, store.py
├── ai/                      # Standalone FastAPI service `nbai` (own pyproject.toml, venv, systemd unit `nbai.service`)
├── share/                   # Git submodule (`KumaTea/bots-share`): auth.py, common.py, data.py, local.py, tools.py
├── docker/                  # Dockerfile, debian.Dockerfile, run-docker.sh, cmd.sh
├── archive/                 # Legacy code (includes `archive/legacy_chat/` from 2026-11 cleanup: `admin.py`, `auth.py`, `removed_legacy.py`)
└── patches/                 # Gitignored local patches
```

---

## Commands, Messages & Callbacks

### Registered Commands (`handlers/register.py`)
| Command(s) | Scope | Gate | Handler | Behavior |
|---|---|---|---|---|
| `/chat` | Group | `@ensure_auth` | `func.chat.cmd.command_chat` | Group-persona LLM chat. If argument is integer `3..98`, fetches up to N preceding messages by ID window and passes them via `override_text`. |
| `/gemini`, `/h*`, `/ne*` | Group | `5273618487` in `-1001932978232` only | `func.gemini.cmd.command_gemini` | Controls Gemini Web (`gemini.google.com/app`) on `desk.lan` via `gemini-bridge`, binds `conv_id <-> msg_id` in `data/gemini/conversations.db`, collapses replies >1000 chars in `<blockquote expandable>`. |
| `/wiki` | Group | `@ensure_auth` | `func.wiki.command_wiki` | Looks up KumaPedia (`fetch_wiki()` skipped at startup), then falls back to zh/en Wikipedia. |
| `/ocr` | Group & Private | `@ensure_auth` | `func.ocr.command_ocr` | Local PP-OCR via `nbai` `/v1/ocr` on replied or attached image (`parse_mode=None`). |
| `/cap` | Group & Private | `@ensure_auth` | `func.cap.command_cap` | Multimodal LLM + local OCR via `nbai` `/v1/ocr/llm` on replied or attached image. |
| `/transcribe`, `/stt` | Group & Private | `@ensure_auth` | `func.voice.command_transcribe` | Transcribes replied/attached voice, video_note, audio, or video (up to 30 min / 512 MiB) via `nbai` `/v1/transcribe`. |
| `/restart`, `/reboot` | Private | `administrators` | `func.debugs.command_reboot` | Calls `stopping()` and `sys.exit(0)` (Docker `--restart=unless-stopped` restarts container). |

*(Retired & archived to `archive/legacy_chat/`: `/smart`, `/debate`, `/allow_gpt`, `GPTAuth`.)*

### Non-Command Group Message Flow (`handlers/messages.py`)
Gated by `@ensure_auth` and `e.is_group and not is_a_command(e)`:
1. Ignores messages from `info.self_id` or starting with `/`.
2. **Reply to bot**: triggers `replied_chat()` → `chat_core()` unless replied message contains `#kuma语音王` (`voice_tag`).
3. **Mention**: if text starts or ends with `@rbskbot`, strips mention and passes it as `override_text` (no in-place `Message` mutation).
4. **Auto Voice STT**: if `message.voice` or `message.video_note` (not hidden-sender forward), runs `react_voice()` if duration `<= 60s` (else `太长不听`), appending `#kuma语音王` and filtering `whisper_blacklist`.

### Callback Queries (`handlers/callbacks.py`)
- `x_<ok|no>_<token>` → `x.sync.on_callback` (admin approval/cancel for X mirror prompt).

---

## Key Subsystems & Design Decisions

### 1. Free-Tier Gemini Cascade & Rate Limiter (`gpt/limits.py`, `gpt/core.py`)
- Google AI Studio free tier enforces **independent per-model quotas** (RPM / RPD resetting at midnight Pacific Time, `America/Los_Angeles`).
- Default cascade (configurable under `[openai]` in `config.ini`):
  1. **Primary**: `gemini-4-hydrogen` (`reasoning_effort = 'low'`, default `rpm = 5`, `rpd = 20`, `first_token_timeout = 20s`).
  2. **Fallback**: `gemini-flash-lite-latest` (`reasoning_effort = 'minimal'`, default `rpm = 15`, `rpd = 500`, `first_token_timeout = 60s`).
- **Failover**: If primary hits its local RPM/RPD cap, or fails before emitting any token (`429`, `5xx`, timeout, connection error, or empty response), `stream_chat()` applies per-model backoff (`60s` on transient 429, full-day mark on daily 429, `30s` on 5xx/timeout, `5s` on connection error; refunds daily RPD on 5xx/connection error) and transparently retries on `gemini-flash-lite-latest` within the same user turn.
- **Per-user cooldown**: Default `5s` (administrators exempt; skipped during failover).
- **Persistence**: Daily counts persist atomically to `data/gpt/usage.json` keyed by PT date so container restarts preserve daily budget tracking.

### 2. Smart Hybrid Delivery & Tiered AI Response Formatting (`func/chat/core.py`, `func/chat/rich.py`, `func/chat/telegraph.py`, `func/chat/format.py`)
- Note: Telegram Bot API 9.5's `sendMessageDraft` (MTProto `SendMessageTextDraftAction`, present in Telethon 1.44) only supports 1-on-1 private chats (`TEXTDRAFT_PEER_INVALID` in groups).
- For group chats, `chat_core()` uses **smart hybrid delivery**:
  - Holds `typing` action from the start with no placeholder message.
  - Replies finishing within `1.5s` (`hybrid_stream_delay`) are sent once via `deliver_ai_response()` (zero edits, zero flicker).
  - Longer replies stream as plain text (`parse_mode=None`) throttled to every `2.0s` (`min_edit_interval`) and `>= 20` new chars, then finalize via `deliver_ai_response()`.
- **Tiered AI delivery** (shared by both `/chat` and `/gemini`, prioritizing older-Telegram compatibility):
  1. **Standard HTML** (`<= 1000` chars, no photos, no rich-only syntax).
  2. **Collapsible quoted block (`<blockquote expandable>`)** (`1001..2000` chars, no photos, no rich-only syntax).
  3. **Telegraph Instant View** (`> 2000` chars without rich-only syntax, OR any response containing external photos/images; sent with `link_preview=True`; account token cached in `data/telegraph/account.json` or `[telegraph] access_token`).
  4. **Telegram Rich Message** (`InputRichMessageMarkdown` via Telethon 1.44 Layer 227 `SendMessageRequest`/`EditMessageRequest`) when rich-only components are present (Markdown tables, LaTeX math, task checkboxes, footnotes); wrapped in `<details><summary>点击查看完整回复</summary>` when `> 1000` chars, unwrapped when `<= 1000` chars. Falls back to Telegraph → split HTML / plain text if limits (30k chars / 450 blocks / 20 table cols) or Telegram errors occur.
- `gpt/tools.py` extracts text from `Message.rich_message` (`extract_rich_message_text()`) so multi-turn `/chat` replies to Rich Messages retain full context.

### 3. Companion AI Service (`func/ai.py` ↔ `ai/nbai/`) & X Mirror (`x/`)
- `func/ai.py` and `func/wiki.py` share a single lazily initialized `aiohttp.ClientSession` (`bot.session.get_http_session()`), closed in `bot.stopping.aclose()`.
- `ai/nbai/` runs via `ai/nbai.service` on `10.3.3.6:12001` (`/v1/transcribe`, `/v1/ocr`, `/v1/ocr/llm`, plus OpenAI/Anthropic/Gemini-compatible routes in `nbai/compat.py`).
- `x/` mirrors `@KumaSpace` → `@KumaTea0` with album/caption bundling, admin approval in `@teasps`, weighted-length fitting, and 3-way deletion sync.

---

## Config Schema & Environments

### `config.ini` (gitignored — never expose values)
- `[tg]`: `api_id`, `api_hash`, `bot_token`
- `[openai]`:
  - Required: `api_key`, `endpoint`
  - Optional overrides (defaults in `common/info.py` & `gpt/limits.py`): `model`, `reasoning_effort`, `rpm`, `rpd`, `first_token_timeout`, `fallback_model` (empty string disables), `fallback_reasoning_effort`, `fallback_rpm`, `fallback_rpd`, `fallback_first_token_timeout`, `user_cooldown`
- `[x]`: `enabled`, `dry_run`, `link_back`
- `[ai]`: `endpoint` (default `http://10.3.3.6:12001`)
- `[gemini]`: optional `endpoint` (default `http://10.3.4.2:12002`), `token`, `timeout` (`600`), `collapse_chars` (`1000`), `telegraph_chars` (`2000`)
- `[telegraph]`: optional `access_token` (if omitted, created automatically and cached in `data/telegraph/account.json`)

### Runtime & Deployment
- **Local (Windows)**: `uv run python main.py` from repo root (`channel == 'local'`, `TEMP_DIR = './data/dev/shm'`).
- **Cloud (Linux Docker)**: Mounted at `/home/kuma/bots/rbsk`, container `rbsk` (`docker/run-docker.sh` → `main.py`, `TEMP_DIR = '/dev/shm'`). Deployed via `./update.sh`.
- **AI Host (`10.3.3.6`)**: `systemd` unit `ai/nbai.service` with config at `/home/kuma/.config/nbai/config.toml`.
- **Browser Host (`desk.lan` / `10.3.4.2`)**: `gemini-bridge.service` in `/opt/gemini-bridge` (`10.3.4.2:12002`), connecting via per-tab CDP (`127.0.0.1:9222`) to `gemini.google.com/app` without touching `xiaohongshu.com` tabs. Automatically enables `"Search Google"` via the `+` (`Upload & tools`) menu on every turn (`DEFAULT_SEARCH_GOOGLE=true`) since Gemini Web resets it on new chats.

---

## Conventions & Gotchas When Adding Features
1. **Adding a new command**: add command names to `common/data.py` if shared, implement under `func/` (with `@ensure_auth` or admin check), re-export in `handlers/functions.py`, and register via `on_command(...)` in `handlers/register.py` **before** `_command_matcher` is built.
2. **Adding an inline callback**: use a distinct `<prefix>_...` byte payload and dispatch in `handlers/callbacks.py`.
3. **Telethon quirks**: bots cannot call `getHistory` (use ID windows); pass `**no_preview` to suppress link previews; use `parse_mode=None` for raw OCR text; never download large media into `/dev/shm` (`TEMP_DIR` is 64 MB in Docker — use `tempfile.TemporaryDirectory()`).
4. **Git hygiene**: public repo (`KumaTea/NextBot`) — **never run `git commit` or `git push` automatically**; leave `share/` submodule untouched unless requested.

---

## Future Plans (Gemini Web)

### 1. Replace Command Aliases with `/gemini` + Leading Flags
- **Goal**: Consolidate the 15 Gemini command aliases (`/gemini`, `/h*`, `/ne*`) down to a single `/gemini` command (optionally keeping a short `/g` alias if desired) with composable leading flags, e.g. `/gemini -ne -mi -ns <prompt>`.
- **Proposed flag set**:
  - Model: `-a` (`auto`), `-h` (`hydrogen`, default effort `high`), `-ne` (`neon`, default effort `medium`).
  - Effort: `-hi` (`high`), `-mi` / `-m` (`medium`), `-lo` / `-l` (`low`).
  - Tools: `-ns` (disable `"Search Google"` for this turn; extensible later for other `+` menu tools like Deep Research / Canvas).
- **Parser rules**:
  - Only consume leading tokens that match the known flag set (stop at first non-flag token or `--`) so normal prompts starting with `- bullet` or negative numbers (`-5`) are never misparsed.
  - Support the same leading flags in **plain reply continuations** (`reply_gemini`) so model/effort/search can be overridden mid-thread without typing `/gemini`.
- **`gemini_bridge` requirement**:
  - Update `_ensure_search_google()` (or rename to `_set_search_google(cdp, enabled: bool)`) so `search_google=False` actively clicks the `"Deselect Search Google"` chip when continuing a thread where Search Google is already active.
  - Wire `search_google` through `func/gemini/client.py` → `POST /v1/chat`.

### 2. Keep Other-User Replies Falling Back to Free LLM API
- Confirmed desired behavior: non-owner replies to `@rbskbot`'s Gemini messages continue falling through in `handlers/messages.py` to `replied_chat()` (free API cascade).

### 3. Conversation Forking via Gemini Web Prompt Editing
- **Goal**: Support branching/forking a Gemini conversation when replying to an earlier (non-latest) turn by leveraging Gemini Web's prompt-edit feature (`Edit text` → `Update`), rather than always appending to the bottom of the thread.
- **Key implementation notes**:
  - Extend `data/gemini/conversations.db` (`message_bindings`) to record `turn_idx` (0-based turn index) and branch/version metadata per bound `(chat_id, message_id)`.
  - **Gemini Web caveat**: Editing turn `k` in Gemini Web mutates the active branch in-place under the same `conv_id` URL (storing prior versions behind a `< 1 / 2 >` switcher rather than creating a new URL). Need to decide how to handle subsequent replies pointing to messages on a superseded branch (either switch the `< 1 / 2 >` version selector via CDP before replying, or warn that the branch was superseded).
  - **CDP flow**: Hover target `user-query` at `turn_idx`, click its `Edit` button, replace text via native CDP input, click `Update`, wait for generation completion, and bind the new assistant message to `(conv_id, turn_idx)` on the new branch.
  - **Simpler interim step (optional)**: Before full edit-forking is built, replying to a non-latest bound message could optionally prepend a brief quote of the replied turn so Gemini knows which earlier point is being referenced.
