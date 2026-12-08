# news-radar

Minimal, zero-database personal discovery radar built with Python + `uv`, ranked in a single structured Gemini call (`gemini-4-neon`, `MEDIUM` thinking), and designed to iterate from any machine or Antigravity Remote Agent via plain Markdown and JSONL files.

## Quick Start (Local or Remote Agent)

```bash
# Install dependencies (Python 3.12+ via uv)
uv sync

# Verify feed fetching & output formatting without spending API credits
uv run python run_digest.py run --hours 72 --mock --dry-run

# Run a live digest with Gemini 4 Neon (MEDIUM thinking)
export GEMINI_API_KEY="your-key"
uv run python run_digest.py run --hours 48

# Rate the latest digest non-interactively (add --queue-liked to move `+` items to Evening Learning)
uv run python run_digest.py rate --ratings "1:+ great primary math,3:- fluff,5:skip" --queue-liked

# Clip any external useful link (X, blogs, arXiv, podcasts) into taste memory + evening queue
uv run python run_digest.py clip --url "https://example.com/essay" --note "sharp first-principles framing"

# Manage tonight's Evening Learning Session
uv run python run_digest.py queue promote                     # promote all `+` picks from latest digest
uv run python run_digest.py queue list                        # view tonight's queue
uv run python run_digest.py queue done <id> --takeaway "..."  # mark learned & feed takeaway into taste model

# Review last 7 days of feedback (including clips & takeaways) and print a proposed unified diff for taste.md
uv run python run_digest.py calibrate

# Open the interactive Web UI locally (live-saves ratings, external clips, and evening queue)
uv run python run_digest.py serve

# Rebuild static UI data manually (also runs automatically after `run`, `rate`, `clip`, and `queue`)
uv run python run_digest.py build-ui
```

## How the Recommendation Loop Works

1. **Daily Discovery (`run`)**: Fetches seeded feeds, dedupes against `seen.jsonl`, and reranks in a single `gemini-4-neon` call grounded in `taste.md`, `people.md`, and your **Learned Taste Memory** (recent manual clips, `+` upvotes, `-` dislikes, and evening learning takeaways).
2. **External Signal (`clip`)**: Paste useful links found anywhere else (UI **+ Clip External Link** button or CLI `clip`). They enter `feedback.jsonl` (`origin: "manual_clip"`), update `people.md`, train future reranks immediately, and surface new RSS/Atom feed candidates in weekly `calibrate`.
3. **Evening Learning Session (`queue`)**: Once you finish rating the daily digest, promote your `+` picks (plus clipped links) into `reading_queue.jsonl` / `learning_queue.md`. Marking an item learned with a 1-line **Key Takeaway** feeds that insight right back into your recommendation model.

## Web UI (Local or GitHub Pages)

The static editorial UI lives in `docs/` (`index.html`, `styles.css`, `app.js`, `data.json`) with zero build steps or external databases:

- **Local live mode:** Run `uv run python run_digest.py serve` and open `http://127.0.0.1:8765`. Ratings, external link clips, and Evening Session actions write straight to disk and refresh `docs/data.json`.
- **Cloud / phone mode (GitHub Pages):** Enable **Settings → Pages → Deploy from branch `main` / `/docs`**. Every `daily-digest.yml` run updates `docs/data.json` automatically. From the UI's **GitHub sync settings**, you can optionally save a fine-grained PAT (`Actions: Write` on this repo) in browser `localStorage` to dispatch `rate-digest.yml`, `clip-link.yml`, and `queue-action.yml` with one click — or copy commands for Antigravity chat / CLI.

## Configuration & GitHub Secrets

Set these in **GitHub Repository Settings → Secrets and variables → Actions**:

| Kind | Name | Required | Purpose |
| --- | --- | --- | --- |
| Secret | `GEMINI_API_KEY` | Yes | Gemini API key for `gemini-4-neon` structured reranking and calibration |
| Secret | `X_BEARER_TOKEN` | Optional | Official X API v2 Bearer Token to fetch curated handles, X Lists, and filtered searches (`type: x` sources auto-skip if unset) |
| Secret | `TELEGRAM_BOT_TOKEN` | Optional | Bot token from `@BotFather` to push daily digests to Telegram |
| Secret | `TELEGRAM_CHAT_ID` | Optional | Target chat/channel ID (Telegram delivery runs only when both secrets are set) |
| Variable | `GEMINI_MODEL` | Optional | Override default model (default: `gemini-4-neon`) |
| Variable | `GEMINI_THINKING_LEVEL` | Optional | Override thinking depth: `LOW`, `MEDIUM` (default), `HIGH`, `XHIGH` |

### Daily Schedule (12:50 PM ET)

The workflow [`.github/workflows/daily-digest.yml`](.github/workflows/daily-digest.yml) runs automatically every day at **12:50 PM EST** (`50 17 * * *`, plus manual `workflow_dispatch` anytime):
- `50 17 * * *` = 12:50 PM EST (UTC-5, Nov–Mar)
- `50 16 * * *` = 12:50 PM EDT (UTC-4, Mar–Nov)

---

## Architecture & Contract (EGM Blueprint)

### System Overview

All state lives in plain, git-tracked files—no SQLite, no hosted DB, no scraping daemon:

- `taste.md` — Evolving ranking rubric, focus weights, penalties, and 10-item/day output contract.
- `feeds.yaml` — Seeded RSS/Atom/YouTube feeds and Hacker News API filters (`min_score: 100`).
- `run_digest.py` — Single-file CLI implementing `run`, `rate`, `clip`, `queue`, `calibrate`, `build-ui`, and `serve`.
- `docs/` — Zero-build Vanilla HTML/CSS/JS editorial UI (`index.html`, `styles.css`, `app.js`, generated `data.json`).
- `digests/YYYY-MM-DD.md` — Daily rendered digests (max 10 items: 8 high-alignment + 2 wild cards).
- `seen.jsonl` — Append-only history of shown/clipped URLs for deduplication.
- `feedback.jsonl` — Append-only `+`/`-`/`skip` ratings, manual clips (`origin: "manual_clip"`), and evening takeaways (`origin: "evening_takeaway"`).
- `reading_queue.jsonl` & `learning_queue.md` — Append-only Evening Learning Session queue and human-readable reading checklist.
- `people.md` — Auto-maintained table of recurring `+` authors (preserves manual notes below `<!-- manual-notes -->`).

### Local Interface

- [`run_digest.py:main`](run_digest.py) / [`run_digest.py:build_parser`](run_digest.py) — CLI entry point with subcommands:
  - `run [--hours 48] [--date YYYY-MM-DD] [--model ...] [--thinking-level MEDIUM] [--max-candidates 80] [--mock] [--dry-run] [--no-telegram]`
  - `rate [--date YYYY-MM-DD] [--ratings "1:+ note,3:- note"] [--queue-liked]`
  - `clip --url <URL> [--title ...] [--author ...] [--category ...] [--note ...] [--no-queue]`
  - `queue {list | promote [--date ...] [--ranks ...] | done <id> [--takeaway ...] | remove <id>}`
  - `calibrate [--days 7] [--model ...] [--thinking-level MEDIUM] [--mock]`
  - `build-ui` — Compiles digests, feedback, clips, evening queue, people, feeds, and taste into `docs/data.json`.
  - `serve [--host 127.0.0.1] [--port 8765]` — Serves `docs/` plus `GET /api/data`, `POST /api/rate`, `POST /api/clip`, and `POST /api/queue`.
- Core functions: `fetch_all_candidates`, `dedupe_and_cap_candidates`, `build_taste_memory`, `rerank_with_gemini`, `rerank_mock`, `clip_external_link`, `queue_promote_digest`, `queue_update_status`, `reduce_reading_queue`, `update_learning_queue_md`, `log_ratings`, `update_people_md`, `build_ui_data`, `write_ui_data`.

### Invariants

- **Hard daily cap**: `MAX_ITEMS_PER_DAY = 10` (up to 8 high-alignment + 2 wild cards).
- **Grounded URLs**: LLM rerank selects candidates by integer `candidate_id`; canonical URLs always come from the fetched candidate objects, never generated text.
- **Gemini 4 Neon compatibility**: Uses Google's OpenAI-compatible Gemini endpoint (`/v1beta/openai/chat/completions`) with `Authorization: Bearer`, `reasoning_effort` (`low`/`medium`/`high`/`xhigh`), and strict `json_schema` output; never sends `thinkingBudget`, `minimal`, or sampling overrides.
- **Non-destructive calibration**: `calibrate` only prints a unified diff (`a/taste.md` → `b/taste.md`) and suggestions to stdout; it never overwrites `taste.md` or `feeds.yaml`.
- **Manual notes safety**: `update_people_md` matches `<!-- manual-notes -->` on its own line and preserves everything from that marker onward.

### Side Effects

- **Network**: HTTP GET to configured feeds in `feeds.yaml` and best-effort metadata fetch on `clip`; HTTP POST to Gemini OpenAI-compatible `chat/completions` endpoint (unless `--mock`); optional HTTP POST to Telegram Bot API `sendMessage`; optional local HTTP server (`serve`).
- **Filesystem**: `run` writes `digests/YYYY-MM-DD.md`, appends `seen.jsonl`, and refreshes `docs/data.json` (skipped on `--dry-run`); `rate` / `clip` / `queue` update `feedback.jsonl`, `seen.jsonl`, `people.md`, `reading_queue.jsonl`, `learning_queue.md`, and `docs/data.json`.

### Verification

- Unit tests: `uv run pytest`
- Live feed & formatting check (no API key required): `uv run python run_digest.py run --hours 72 --mock --dry-run`
- UI build check: `uv run python run_digest.py build-ui`
