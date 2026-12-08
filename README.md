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

# Rate the latest digest non-interactively (great from any agent chat)
uv run python run_digest.py rate --ratings "1:+ great primary math,3:- fluff,5:skip"

# Or rate interactively item by item
uv run python run_digest.py rate

# Review last 7 days of feedback and print a proposed unified diff for taste.md
uv run python run_digest.py calibrate
```

## Configuration & GitHub Secrets

Set these in **GitHub Repository Settings → Secrets and variables → Actions**:

| Kind | Name | Required | Purpose |
| --- | --- | --- | --- |
| Secret | `GEMINI_API_KEY` | Yes | Gemini API key for `gemini-4-neon` structured reranking and calibration |
| Secret | `TELEGRAM_BOT_TOKEN` | Optional | Bot token from `@BotFather` to push daily digests to Telegram |
| Secret | `TELEGRAM_CHAT_ID` | Optional | Target chat/channel ID (Telegram delivery runs only when both secrets are set) |
| Variable | `GEMINI_MODEL` | Optional | Override default model (default: `gemini-4-neon`) |
| Variable | `GEMINI_THINKING_LEVEL` | Optional | Override thinking depth: `LOW`, `MEDIUM` (default), `HIGH`, `XHIGH` |

### Enabling the Daily Schedule (12:50 PM ET)

The workflow [`.github/workflows/daily-digest.yml`](.github/workflows/daily-digest.yml) starts in **manual-only** (`workflow_dispatch`) mode so you can verify secrets first via **Actions → Daily Discovery Radar → Run workflow**.

When ready for automatic daily runs, uncomment the `schedule` block in `.github/workflows/daily-digest.yml`:
- `50 17 * * *` = 12:50 PM EST (UTC-5, Nov–Mar)
- `50 16 * * *` = 12:50 PM EDT (UTC-4, Mar–Nov)

---

## Architecture & Contract (EGM Blueprint)

### System Overview

All state lives in plain, git-tracked files—no SQLite, no hosted DB, no scraping daemon:

- `taste.md` — Evolving ranking rubric, focus weights, penalties, and 5-item/day output contract.
- `feeds.yaml` — Seeded RSS/Atom/YouTube feeds and Hacker News API filters (`min_score: 100`).
- `run_digest.py` — Single-file CLI implementing `run`, `rate`, and `calibrate`.
- `digests/YYYY-MM-DD.md` — Daily rendered digests (max 5 items: 4 high-alignment + 1 wild card).
- `seen.jsonl` — Append-only history of shown URLs for deduplication.
- `feedback.jsonl` — Append-only `+`/`-`/`skip` ratings and 1-line notes.
- `people.md` — Auto-maintained table of recurring `+` authors (preserves manual notes below `<!-- manual-notes -->`).

### Local Interface

- [`run_digest.py:main`](run_digest.py) / [`run_digest.py:build_parser`](run_digest.py) — CLI entry point with subcommands:
  - `run [--hours 48] [--date YYYY-MM-DD] [--model ...] [--thinking-level MEDIUM] [--max-candidates 80] [--mock] [--dry-run] [--no-telegram]`
  - `rate [--date YYYY-MM-DD] [--ratings "1:+ note,3:- note"]`
  - `calibrate [--days 7] [--model ...] [--thinking-level MEDIUM] [--mock]`
- Core functions: `fetch_all_candidates`, `dedupe_and_cap_candidates`, `rerank_with_gemini`, `rerank_mock`, `format_digest_markdown`, `parse_digest_markdown`, `parse_ratings_arg`, `update_people_md`.

### Invariants

- **Hard daily cap**: `MAX_ITEMS_PER_DAY = 5` (up to 4 high-alignment + 1 wild card).
- **Grounded URLs**: LLM rerank selects candidates by integer `candidate_id`; canonical URLs always come from the fetched candidate objects, never generated text.
- **Gemini 4 Neon compatibility**: Uses Google's OpenAI-compatible Gemini endpoint (`/v1beta/openai/chat/completions`) with `Authorization: Bearer`, `reasoning_effort` (`low`/`medium`/`high`/`xhigh`), and strict `json_schema` output; never sends `thinkingBudget`, `minimal`, or sampling overrides.
- **Non-destructive calibration**: `calibrate` only prints a unified diff (`a/taste.md` → `b/taste.md`) and suggestions to stdout; it never overwrites `taste.md` or `feeds.yaml`.
- **Manual notes safety**: `update_people_md` preserves everything from `<!-- manual-notes -->` onward.

### Side Effects

- **Network**: HTTP GET to configured feeds in `feeds.yaml`; HTTP POST to Gemini `generateContent` REST API (unless `--mock`); optional HTTP POST to Telegram Bot API `sendMessage`.
- **Filesystem**: `run` writes `digests/YYYY-MM-DD.md` and appends to `seen.jsonl` (skipped on `--dry-run`); `rate` appends to `feedback.jsonl` and rewrites the generated section of `people.md`.

### Verification

- Unit tests: `uv run pytest`
- Live feed & formatting check (no API key required): `uv run python run_digest.py run --hours 72 --mock --dry-run`
