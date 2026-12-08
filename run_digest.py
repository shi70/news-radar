#!/usr/bin/env python3
"""Minimal, zero-database personal discovery radar CLI.

Subcommands:
  run        Fetch recent items, dedupe against seen.jsonl, rerank via Gemini,
             save digests/YYYY-MM-DD.md, append seen.jsonl, and optionally notify Telegram.
  rate       Log +/-/skip ratings + 1-line notes to feedback.jsonl and update people.md.
  calibrate  Analyze last 7 days of feedback.jsonl and print a proposed unified diff
             for taste.md plus author/feed suggestions (never auto-overwrites).
"""

from __future__ import annotations

import argparse
import calendar
import concurrent.futures
import dataclasses
import difflib
import functools
import html
import http.server
import json
import os
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from zoneinfo import ZoneInfo

import feedparser
import httpx
import yaml

REPO_ROOT = Path(__file__).resolve().parent
TASTE_PATH = REPO_ROOT / "taste.md"
FEEDS_PATH = REPO_ROOT / "feeds.yaml"
SEEN_PATH = REPO_ROOT / "seen.jsonl"
FEEDBACK_PATH = REPO_ROOT / "feedback.jsonl"
PEOPLE_PATH = REPO_ROOT / "people.md"
DIGESTS_DIR = REPO_ROOT / "digests"
DOCS_DIR = REPO_ROOT / "docs"
UI_DATA_PATH = DOCS_DIR / "data.json"

DEFAULT_MODEL = "gemini-4-neon"
DEFAULT_THINKING_LEVEL = "MEDIUM"
VALID_THINKING_LEVELS = ("LOW", "MEDIUM", "HIGH", "XHIGH")
DEFAULT_GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_TZ = ZoneInfo("America/New_York")
MAX_ITEMS_PER_DAY = 5
USER_AGENT = (
    "Mozilla/5.0 (compatible; news-radar/0.1; +https://github.com/shi70/news-radar)"
)

TRACKING_QUERY_PARAMS = {
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "ref",
    "ref_src",
    "si",
    "source",
    "feature",
}

PEOPLE_MANUAL_MARKER = "<!-- manual-notes -->"


@dataclasses.dataclass
class Candidate:
    title: str
    url: str
    normalized_url: str
    author: str
    source: str
    published_at: datetime
    summary: str
    category_hint: str = "Mixed"
    hn_score: int | None = None
    hn_comments: int | None = None


@dataclasses.dataclass
class DigestItem:
    rank: int
    title: str
    author: str
    source: str
    url: str
    score: int
    category: str
    is_wildcard: bool
    why_it_passed: str


class _HTMLStripper(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def get_text(self) -> str:
        return " ".join("".join(self._parts).split())


def strip_html(raw: str, max_chars: int = 500) -> str:
    if not raw:
        return ""
    stripper = _HTMLStripper()
    try:
        stripper.feed(html.unescape(raw))
        text = stripper.get_text()
    except Exception:
        text = re.sub(r"<[^>]+>", " ", html.unescape(raw))
        text = " ".join(text.split())
    if len(text) > max_chars:
        return text[: max_chars - 1].rstrip() + "…"
    return text


def normalize_url(url: str) -> str:
    url = url.strip()
    if not url:
        return ""
    parsed = urlparse(url)
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    kept_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_QUERY_PARAMS
    ]
    kept_query.sort()
    query = urlencode(kept_query)
    return urlunparse((scheme, netloc, path, "", query, ""))


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            print(f"[warn] skipping malformed JSON on {path.name}:{line_no}: {exc}", file=sys.stderr)
    return rows


def append_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    if not records:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def load_seen_urls(seen_path: Path = SEEN_PATH) -> set[str]:
    seen: set[str] = set()
    for row in read_jsonl(seen_path):
        url = str(row.get("url") or "").strip()
        norm = str(row.get("normalized_url") or "").strip()
        if url:
            seen.add(url)
            seen.add(normalize_url(url))
        if norm:
            seen.add(norm)
    return seen


def load_feeds_config(feeds_path: Path = FEEDS_PATH) -> list[dict[str, Any]]:
    data = yaml.safe_load(feeds_path.read_text(encoding="utf-8")) or {}
    sources = data.get("sources") or []
    if not isinstance(sources, list):
        raise ValueError(f"{feeds_path} must contain a top-level 'sources' list")
    return sources


def _fetch_hn_source(
    client: httpx.Client, source_cfg: dict[str, Any], cutoff: datetime
) -> list[Candidate]:
    name = source_cfg["name"]
    url = source_cfg["url"]
    min_score = int(source_cfg.get("min_score", 100))
    max_scan = int(source_cfg.get("max_scan", 120))
    category_hint = str(source_cfg.get("category_hint", "Mixed"))

    resp = client.get(url)
    resp.raise_for_status()
    story_ids = resp.json()[:max_scan]

    item_base = "https://hacker-news.firebaseio.com/v0/item/{item_id}.json"

    def fetch_item(item_id: int) -> dict[str, Any] | None:
        try:
            r = client.get(item_base.format(item_id=item_id))
            r.raise_for_status()
            return r.json()
        except Exception:
            return None

    candidates: list[Candidate] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        for item in pool.map(fetch_item, story_ids):
            if not isinstance(item, dict):
                continue
            if item.get("type") != "story" or item.get("deleted") or item.get("dead"):
                continue
            score = int(item.get("score") or 0)
            if score <= min_score:
                continue
            ts = item.get("time")
            if not ts:
                continue
            published_at = datetime.fromtimestamp(int(ts), tz=timezone.utc)
            if published_at < cutoff:
                continue

            item_id = item["id"]
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            item_url = str(item.get("url") or f"https://news.ycombinator.com/item?id={item_id}").strip()
            author = str(item.get("by") or "HN submitter").strip()
            descendants = int(item.get("descendants") or 0)
            host = urlparse(item_url).netloc.removeprefix("www.")
            text_excerpt = strip_html(str(item.get("text") or ""), max_chars=300)
            summary = f"HN score: {score}, comments: {descendants}, domain: {host}."
            if text_excerpt:
                summary = f"{summary} {text_excerpt}"

            candidates.append(
                Candidate(
                    title=title,
                    url=item_url,
                    normalized_url=normalize_url(item_url),
                    author=author,
                    source=name,
                    published_at=published_at,
                    summary=summary,
                    category_hint=category_hint,
                    hn_score=score,
                    hn_comments=descendants,
                )
            )
    return candidates


def _extract_entry_datetime(entry: Any) -> datetime | None:
    for attr in ("published_parsed", "updated_parsed", "created_parsed"):
        parsed = entry.get(attr)
        if parsed is not None:
            try:
                return datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc)
            except Exception:
                continue
    return None


def _clean_author_name(author: str) -> str:
    cleaned = re.sub(r"\s*\([^)]*@[^)]*\)", "", author)
    cleaned = re.sub(r"\s*<[^>]*@[^>]*>", "", cleaned)
    return " ".join(cleaned.split()).strip()


def _extract_entry_author(entry: Any, source_cfg: dict[str, Any], feed_title: str) -> str:
    author = (entry.get("author") or "").strip()
    if not author:
        detail = entry.get("author_detail") or {}
        if isinstance(detail, dict):
            author = (detail.get("name") or "").strip()
    if not author:
        authors = entry.get("authors") or []
        names = [a.get("name", "").strip() for a in authors if isinstance(a, dict) and a.get("name")]
        if names:
            author = ", ".join(names)
    if not author:
        author = str(source_cfg.get("default_author") or feed_title or source_cfg["name"]).strip()
    return _clean_author_name(author) or str(source_cfg.get("default_author") or source_cfg["name"])


def _extract_entry_summary(entry: Any) -> str:
    raw = entry.get("summary") or entry.get("description") or ""
    if not raw and entry.get("content"):
        content_list = entry.get("content") or []
        if content_list and isinstance(content_list[0], dict):
            raw = content_list[0].get("value") or ""
    if not raw and entry.get("media_description"):
        raw = entry.get("media_description") or ""
    return strip_html(str(raw), max_chars=500)


def _fetch_rss_source(
    client: httpx.Client, source_cfg: dict[str, Any], cutoff: datetime
) -> list[Candidate]:
    name = source_cfg["name"]
    url = source_cfg["url"]
    category_hint = str(source_cfg.get("category_hint", "Mixed"))

    resp: httpx.Response | None = None
    for attempt in range(2):
        resp = client.get(url)
        if resp.status_code in (429, 503) and attempt == 0:
            time.sleep(2.0)
            continue
        resp.raise_for_status()
        break
    assert resp is not None
    parsed = feedparser.parse(resp.text)
    feed_title = str(getattr(parsed.feed, "title", "") or name).strip()

    candidates: list[Candidate] = []
    for entry in parsed.entries:
        published_at = _extract_entry_datetime(entry)
        if published_at is None or published_at < cutoff:
            continue
        title = strip_html(str(entry.get("title") or ""), max_chars=240)
        link = str(entry.get("link") or "").strip()
        if not title or not link:
            continue
        author = _extract_entry_author(entry, source_cfg, feed_title)
        summary = _extract_entry_summary(entry)
        candidates.append(
            Candidate(
                title=title,
                url=link,
                normalized_url=normalize_url(link),
                author=author,
                source=name,
                published_at=published_at,
                summary=summary,
                category_hint=category_hint,
            )
        )
    return candidates


def fetch_all_candidates(
    sources: list[dict[str, Any]], hours: int
) -> tuple[list[Candidate], dict[str, int]]:
    cutoff = datetime.now(tz=timezone.utc) - timedelta(hours=hours)
    all_candidates: list[Candidate] = []
    stats: dict[str, int] = {}

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, application/json, text/xml;q=0.9, */*;q=0.8",
    }
    with httpx.Client(headers=headers, timeout=20.0, follow_redirects=True) as client:
        for src in sources:
            src_name = src.get("name", src.get("url", "unknown"))
            src_type = str(src.get("type", "rss")).lower()
            try:
                if src_type == "hackernews":
                    items = _fetch_hn_source(client, src, cutoff)
                elif src_type in ("rss", "atom", "youtube"):
                    items = _fetch_rss_source(client, src, cutoff)
                else:
                    print(f"[warn] unsupported source type '{src_type}' for {src_name}", file=sys.stderr)
                    continue
                stats[src_name] = len(items)
                all_candidates.extend(items)
            except Exception as exc:
                stats[src_name] = -1
                print(f"[warn] failed fetching {src_name} ({src.get('url')}): {exc}", file=sys.stderr)

    return all_candidates, stats


def dedupe_and_cap_candidates(
    candidates: list[Candidate], seen_urls: set[str], max_candidates: int
) -> list[Candidate]:
    fresh: list[Candidate] = []
    local_seen: set[str] = set()
    for c in candidates:
        if c.url in seen_urls or c.normalized_url in seen_urls:
            continue
        if c.normalized_url in local_seen:
            continue
        local_seen.add(c.normalized_url)
        fresh.append(c)

    # Preserve all curated feed items first so high-volume HN doesn't crowd them out.
    curated = sorted(
        [c for c in fresh if c.hn_score is None],
        key=lambda x: x.published_at,
        reverse=True,
    )
    hn = sorted(
        [c for c in fresh if c.hn_score is not None],
        key=lambda x: (x.hn_score or 0, x.published_at),
        reverse=True,
    )
    combined = curated + hn
    return combined[:max_candidates]


def _get_gemini_api_key() -> str:
    return (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()


def _gemini_generate_json(
    *,
    api_key: str,
    model: str,
    thinking_level: str,
    system_prompt: str,
    user_prompt: str,
    json_schema: dict[str, Any],
    schema_name: str = "structured_response",
) -> dict[str, Any]:
    level = thinking_level.upper()
    if level not in VALID_THINKING_LEVELS:
        raise ValueError(
            f"Invalid thinking level '{thinking_level}'. Choose from {', '.join(VALID_THINKING_LEVELS)}."
        )

    api_base = os.environ.get("GEMINI_API_BASE", DEFAULT_GEMINI_API_BASE).rstrip("/")
    endpoint = f"{api_base}/openai/chat/completions"

    # Gemini 4 Neon via Google's OpenAI-compatible endpoint:
    # - Standard Authorization: Bearer auth works both locally/in CI and with proxy-swapped http_secrets.
    # - Maps reasoning_effort (low/medium/high/xhigh) onto Gemini 4 thinkingLevel.
    # - Omit sampling overrides and cramped max_tokens (shared with thinking tokens).
    payload: dict[str, Any] = {
        "model": model,
        "reasoning_effort": level.lower(),
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": schema_name,
                "strict": True,
                "schema": json_schema,
            },
        },
    }

    with httpx.Client(timeout=180.0) as client:
        resp = client.post(
            endpoint,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            json=payload,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Gemini API error ({resp.status_code}): {resp.text[:800]}")
        data = resp.json()

    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"Gemini returned no choices: {json.dumps(data)[:600]}")

    first = choices[0]
    finish_reason = first.get("finish_reason")
    if finish_reason not in (None, "stop"):
        print(f"[warn] Gemini finish_reason={finish_reason}", file=sys.stderr)

    raw_text = str((first.get("message") or {}).get("content") or "").strip()
    if not raw_text:
        raise RuntimeError("Gemini returned an empty response body.")
    return json.loads(raw_text)


def rerank_with_gemini(
    candidates: list[Candidate],
    taste_md: str,
    people_md: str,
    *,
    api_key: str,
    model: str,
    thinking_level: str,
) -> list[DigestItem]:
    target_count = min(MAX_ITEMS_PER_DAY, len(candidates))
    schema = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "description": (
                    f"Up to {target_count} selected items (hard cap 5: up to 4 high-alignment "
                    "+ 1 wild card from an adjacent or contrarian domain)."
                ),
                "maxItems": target_count,
                "items": {
                    "type": "object",
                    "properties": {
                        "candidate_id": {
                            "type": "integer",
                            "description": "Exact integer id from the provided candidates list.",
                        },
                        "title": {"type": "string"},
                        "author": {
                            "type": "string",
                            "description": (
                                "Extracted specific human author/creator name when identifiable; "
                                "otherwise the feed/HN author handle."
                            ),
                        },
                        "source": {"type": "string"},
                        "score": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 10,
                        },
                        "category": {
                            "type": "string",
                            "description": (
                                "Short category label such as 'AI & Agents', "
                                "'AI Infra & Finance', or 'Wild Card'."
                            ),
                        },
                        "is_wildcard": {"type": "boolean"},
                        "why_it_passed": {
                            "type": "string",
                            "description": "Exactly 1 crisp sentence explaining why this passed the taste rubric.",
                        },
                    },
                    "required": [
                        "candidate_id",
                        "title",
                        "author",
                        "source",
                        "score",
                        "category",
                        "is_wildcard",
                        "why_it_passed",
                    ],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["items"],
        "additionalProperties": False,
    }

    system_prompt = (
        "You are a ruthlessly selective research editor curating a personal daily discovery radar.\n"
        "Follow taste.md strictly:\n"
        "- Hard cap: at most 5 items (aim for 4 high-alignment items + 1 wild card from an adjacent "
        "or contrarian domain when candidates permit).\n"
        "- Only pick items from the provided candidate list using their exact integer candidate_id.\n"
        "- Never invent URLs, stats, or claims not supported by the candidate metadata.\n"
        "- Always extract the specific human author/creator name when present in the metadata.\n"
        "- Keep why_it_passed to one crisp, concrete sentence."
    )

    serialized_candidates = [
        {
            "id": idx,
            "title": c.title,
            "url": c.url,
            "author": c.author,
            "source": c.source,
            "published_at": c.published_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "category_hint": c.category_hint,
            "summary": c.summary,
        }
        for idx, c in enumerate(candidates)
    ]

    user_prompt = (
        "## taste.md\n"
        f"{taste_md.strip()}\n\n"
        "## people.md (previously upvoted voices, if any)\n"
        f"{people_md.strip()}\n\n"
        f"## Candidates ({len(serialized_candidates)} items)\n"
        f"{json.dumps(serialized_candidates, ensure_ascii=False, indent=2)}\n"
    )

    result = _gemini_generate_json(
        api_key=api_key,
        model=model,
        thinking_level=thinking_level,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        json_schema=schema,
    )

    raw_items = result.get("items") or []
    picked: list[DigestItem] = []
    used_ids: set[int] = set()
    for entry in raw_items:
        cid = entry.get("candidate_id")
        if not isinstance(cid, int) or cid < 0 or cid >= len(candidates) or cid in used_ids:
            continue
        used_ids.add(cid)
        cand = candidates[cid]
        score = max(1, min(10, int(entry.get("score") or 7)))
        why = " ".join(str(entry.get("why_it_passed") or "").split())
        picked.append(
            DigestItem(
                rank=0,
                title=str(entry.get("title") or cand.title).strip(),
                author=str(entry.get("author") or cand.author).strip(),
                source=str(entry.get("source") or cand.source).strip(),
                url=cand.url,  # Always ground URL to fetched candidate
                score=score,
                category=str(entry.get("category") or cand.category_hint).strip(),
                is_wildcard=bool(entry.get("is_wildcard", False)),
                why_it_passed=why or "Strong alignment with taste rubric.",
            )
        )
        if len(picked) >= MAX_ITEMS_PER_DAY:
            break

    # Put high-alignment items first (by score desc), wild card last.
    primary = sorted([i for i in picked if not i.is_wildcard], key=lambda x: x.score, reverse=True)
    wildcards = sorted([i for i in picked if i.is_wildcard], key=lambda x: x.score, reverse=True)
    ordered = (primary[:4] + wildcards[:1] + primary[4:] + wildcards[1:])[:MAX_ITEMS_PER_DAY]
    for idx, item in enumerate(ordered, start=1):
        item.rank = idx
    return ordered


def rerank_mock(candidates: list[Candidate]) -> list[DigestItem]:
    """Deterministic local heuristic scorer for testing without an LLM API key."""
    ai_keywords = {
        "ai", "llm", "agent", "agents", "eval", "evals", "benchmark", "benchmarks",
        "model", "reasoning", "training", "inference", "claude", "gemini", "gpt",
        "coding", "prompt", "transformer", "rl", "alignment", "workflow",
    }
    infra_finance_keywords = {
        "gpu", "nvidia", "tsmc", "semiconductor", "datacenter", "power", "capex",
        "valuation", "earnings", "filing", "10-k", "economics", "margin", "market",
        "invest", "investing", "capital", "compute", "chip", "chips", "yield", "cost",
    }
    signal_keywords = {
        "benchmark", "data", "numbers", "latency", "post-mortem", "architecture",
        "first-principles", "trade-off", "trade-offs", "filing", "analysis",
        "empirical", "measure", "measured", "paper", "study", "lessons",
    }
    penalty_patterns = (
        r"\btop \d+\b",
        r"\b\d+ ways\b",
        r"\b\d+ tools\b",
        r"\bweekly recap\b",
        r"\broundup\b",
        r"\bbreaking:\b",
        r"\bslammed\b",
        r"\bdestroys\b",
    )

    scored: list[tuple[float, str, str, Candidate]] = []
    for cand in candidates:
        blob = f"{cand.title} {cand.summary}".lower()
        tokens = set(re.findall(r"[a-z0-9\-]+", blob))
        ai_hits = len(tokens & ai_keywords)
        fin_hits = len(tokens & infra_finance_keywords)
        sig_hits = len(tokens & signal_keywords)

        base = 5.0
        if cand.hn_score is None:
            base += 1.4  # Curated high-signal newsletter/podcast source
        else:
            base += min(2.0, (cand.hn_score - 100) / 300.0)

        focus_bonus = min(2.5, (ai_hits + fin_hits) * 0.6)
        signal_bonus = min(1.5, sig_hits * 0.5)
        penalty = 2.0 if any(re.search(pat, blob) for pat in penalty_patterns) else 0.0

        raw_score = max(1.0, min(10.0, base + focus_bonus + signal_bonus - penalty))

        if ai_hits == 0 and fin_hits == 0 and cand.category_hint == "Mixed":
            category = "Wild Card"
            reason = (
                f"[mock] High-engagement adjacent/contrarian pick from {cand.source} "
                f"outside core AI/finance feeds."
            )
        elif fin_hits > ai_hits or cand.category_hint == "AI Infra & Finance":
            category = "AI Infra & Finance"
            reason = (
                f"[mock] Aligns with AI infrastructure economics/finance focus "
                f"from {cand.source} ({cand.author})."
            )
        else:
            category = "AI & Agents"
            reason = (
                f"[mock] Aligns with frontier AI/agents/evals focus "
                f"from {cand.source} ({cand.author})."
            )

        scored.append((raw_score, category, reason, cand))

    scored.sort(key=lambda x: (x[0], x[3].published_at), reverse=True)

    primary_pool = [row for row in scored if row[1] != "Wild Card"]
    wildcard_pool = [row for row in scored if row[1] == "Wild Card"]

    selected_primary: list[tuple[float, str, str, Candidate]] = []
    source_counts: dict[str, int] = defaultdict(int)
    for row in primary_pool:
        src = row[3].source
        if source_counts[src] >= 2 and len(primary_pool) > 4:
            continue
        selected_primary.append(row)
        source_counts[src] += 1
        if len(selected_primary) == 4:
            break

    # Pick 1 wild card if available, otherwise pick a distinct-source runner-up.
    chosen_urls = {r[3].normalized_url for r in selected_primary}
    selected_wildcard: list[tuple[float, str, str, Candidate]] = []
    for row in wildcard_pool:
        if row[3].normalized_url not in chosen_urls:
            selected_wildcard.append(row)
            chosen_urls.add(row[3].normalized_url)
            break
    if not selected_wildcard:
        for row in scored:
            if row[3].normalized_url not in chosen_urls:
                selected_wildcard.append(
                    (
                        row[0],
                        "Wild Card",
                        f"[mock] Adjacent/diverse perspective from {row[3].source} ({row[3].author}).",
                        row[3],
                    )
                )
                chosen_urls.add(row[3].normalized_url)
                break

    final_rows = (selected_primary + selected_wildcard)[:MAX_ITEMS_PER_DAY]
    items: list[DigestItem] = []
    for idx, (score_f, category, reason, cand) in enumerate(final_rows, start=1):
        items.append(
            DigestItem(
                rank=idx,
                title=cand.title,
                author=cand.author,
                source=cand.source,
                url=cand.url,
                score=max(1, min(10, round(score_f))),
                category=category,
                is_wildcard=(category == "Wild Card"),
                why_it_passed=reason,
            )
        )
    return items


def format_digest_markdown(
    items: list[DigestItem],
    *,
    digest_date: str,
    hours: int,
    total_fetched: int,
    fresh_candidates: int,
    model_label: str,
) -> str:
    now_str = datetime.now(tz=DEFAULT_TZ).strftime("%Y-%m-%d %H:%M %Z")
    lines = [
        f"# Daily Discovery Radar — {digest_date}",
        "",
        (
            f"_Generated: {now_str} | Window: last {hours}h | "
            f"Fetched: {total_fetched} | Unseen candidates: {fresh_candidates} | "
            f"Scorer: {model_label}_"
        ),
        "",
    ]
    for item in items:
        wc_tag = " *(Wild Card)*" if item.is_wildcard else ""
        lines.extend(
            [
                f"## {item.rank}. [{item.title}]({item.url}){wc_tag}",
                f"- **Author / Source:** {item.author} — {item.source}",
                f"- **URL:** {item.url}",
                f"- **Score:** {item.score}/10",
                f"- **Category:** {item.category}",
                f"- **Why it passed:** {item.why_it_passed}",
                "",
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


def format_telegram_html(items: list[DigestItem], digest_date: str) -> str:
    lines = [f"<b>Daily Discovery Radar — {html.escape(digest_date)}</b>", ""]
    for item in items:
        wc = " [Wild Card]" if item.is_wildcard else ""
        title_esc = html.escape(item.title)
        url_esc = html.escape(item.url, quote=True)
        author_source = html.escape(f"{item.author} — {item.source}")
        cat_esc = html.escape(item.category)
        why_esc = html.escape(item.why_it_passed)
        lines.append(
            f'{item.rank}. <a href="{url_esc}"><b>{title_esc}</b></a>{html.escape(wc)}\n'
            f"   <i>{author_source}</i> | {item.score}/10 | {cat_esc}\n"
            f"   {why_esc}"
        )
        lines.append("")
    return "\n".join(lines).strip()


def send_telegram_message(text_html: str, bot_token: str, chat_id: str) -> None:
    endpoint = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    chunks = [text_html[i : i + 3900] for i in range(0, len(text_html), 3900)]
    with httpx.Client(timeout=20.0) as client:
        for chunk in chunks:
            resp = client.post(
                endpoint,
                json={
                    "chat_id": chat_id,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            resp.raise_for_status()


def parse_digest_markdown(path: Path) -> list[DigestItem]:
    content = path.read_text(encoding="utf-8")
    sections = re.split(r"(?m)^##\s+", content)
    items: list[DigestItem] = []

    for section in sections[1:]:
        lines = section.strip().splitlines()
        if not lines:
            continue
        header = lines[0].strip()
        m_header = re.match(
            r"^(\d+)\.\s+\[(.+?)\]\((.+?)\)(\s+\*\(Wild Card\)\*)?\s*$", header
        )
        if not m_header:
            continue
        rank = int(m_header.group(1))
        title = m_header.group(2).strip()
        url = m_header.group(3).strip()
        is_wildcard = bool(m_header.group(4))

        author = "Unknown"
        source = "Unknown"
        score = 0
        category = "Wild Card" if is_wildcard else "Uncategorized"
        why = ""

        for line in lines[1:]:
            line = line.strip()
            if line.startswith("- **Author / Source:**"):
                val = line.split(":**", 1)[1].strip()
                if " — " in val:
                    author, source = [p.strip() for p in val.split(" — ", 1)]
                else:
                    author = val
                    source = val
            elif line.startswith("- **URL:**"):
                url = line.split(":**", 1)[1].strip()
            elif line.startswith("- **Score:**"):
                m_score = re.search(r"(\d+)", line.split(":**", 1)[1])
                if m_score:
                    score = int(m_score.group(1))
            elif line.startswith("- **Category:**"):
                category = line.split(":**", 1)[1].strip()
            elif line.startswith("- **Why it passed:**"):
                why = line.split(":**", 1)[1].strip()

        items.append(
            DigestItem(
                rank=rank,
                title=title,
                author=author,
                source=source,
                url=url,
                score=score,
                category=category,
                is_wildcard=is_wildcard or category.lower() == "wild card",
                why_it_passed=why,
            )
        )
    return items


def find_digest_path(date_str: str | None) -> Path:
    if date_str:
        path = DIGESTS_DIR / f"{date_str}.md"
        if not path.exists():
            raise FileNotFoundError(f"Digest not found: {path}")
        return path
    if not DIGESTS_DIR.exists():
        raise FileNotFoundError("No digests/ directory found yet. Run `run_digest.py run` first.")
    candidates = sorted(DIGESTS_DIR.glob("*.md"))
    if not candidates:
        raise FileNotFoundError("No digest markdown files found in digests/.")
    return candidates[-1]


def parse_ratings_arg(raw: str) -> list[tuple[int, str, str]]:
    """Parse specs like '1:+ great math,3:- fluff,2:skip'."""
    parts = re.split(r"[,;]\s*(?=\d+\s*:\s*(?:\+|-|skip\b))", raw.strip(), flags=re.IGNORECASE)
    parsed: list[tuple[int, str, str]] = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        m = re.match(r"^(\d+)\s*:\s*(\+|-|skip\b)(?:\s+(.*))?$", part, flags=re.IGNORECASE)
        if not m:
            raise ValueError(
                f"Could not parse rating '{part}'. Expected format like '1:+ great math,3:- fluff,2:skip'."
            )
        rank = int(m.group(1))
        rating = m.group(2).lower()
        note = " ".join((m.group(3) or "").split())
        parsed.append((rank, rating, note))
    return parsed


def update_people_md(feedback_path: Path = FEEDBACK_PATH, people_path: Path = PEOPLE_PATH) -> None:
    rows = read_jsonl(feedback_path)
    stats: dict[str, dict[str, Any]] = {}

    for row in rows:
        rating = str(row.get("rating") or "").strip().lower()
        if rating not in ("+", "-"):
            continue
        author = str(row.get("author") or "").strip()
        if not author or author.lower() in ("unknown", "hn submitter"):
            continue
        key = author.lower()
        entry = stats.setdefault(
            key,
            {
                "name": author,
                "sources": set(),
                "up": 0,
                "down": 0,
                "last_seen": "",
                "notes": [],
            },
        )
        if row.get("source"):
            entry["sources"].add(str(row["source"]).strip())
        if rating == "+":
            entry["up"] += 1
        else:
            entry["down"] += 1
        date_val = str(row.get("digest_date") or str(row.get("timestamp", ""))[:10])
        if date_val > entry["last_seen"]:
            entry["last_seen"] = date_val
        note = str(row.get("note") or "").strip()
        if note and rating == "+" and note not in entry["notes"]:
            entry["notes"].append(note)

    recurring = sorted(
        [e for e in stats.values() if e["up"] >= 2],
        key=lambda x: (-x["up"], x["down"], -len(x["notes"]), x["name"].lower()),
    )
    watchlist = sorted(
        [e for e in stats.values() if e["up"] == 1],
        key=lambda x: (x["last_seen"], x["name"].lower()),
        reverse=True,
    )

    manual_tail = (
        f"{PEOPLE_MANUAL_MARKER}\n"
        "## Manual Notes\n\n"
        "- Add authors, newsletters, or feeds you want to keep an eye on here.\n"
    )
    if people_path.exists():
        existing = people_path.read_text(encoding="utf-8")
        marker_match = re.search(rf"(?m)^{re.escape(PEOPLE_MANUAL_MARKER)}\s*$", existing)
        if marker_match:
            manual_tail = existing[marker_match.start() :].lstrip("\n")

    def _escape_cell(text: str) -> str:
        return text.replace("|", "\\|").replace("\n", " ").strip()

    lines = [
        "# People Worth Following",
        "",
        "> Auto-updated by `uv run python run_digest.py rate` from `+` entries in `feedback.jsonl`.",
        f"> Add manual notes below the `{PEOPLE_MANUAL_MARKER}` marker; everything above it is regenerated.",
        "",
        "## Recurring Voices (2+ Upvotes)",
        "",
    ]
    if recurring:
        lines.append("| Author | Sources | `+` | `-` | Last Seen | Notes |")
        lines.append("| --- | --- | ---: | ---: | --- | --- |")
        for e in recurring:
            sources_str = ", ".join(sorted(e["sources"])) or "—"
            notes_str = "; ".join(e["notes"][-3:]) or "—"
            lines.append(
                f"| {_escape_cell(e['name'])} | {_escape_cell(sources_str)} | "
                f"{e['up']} | {e['down']} | {e['last_seen'] or '—'} | {_escape_cell(notes_str)} |"
            )
    else:
        lines.append("_None yet. Rate digests with `uv run python run_digest.py rate` to surface recurring voices._")

    lines.extend(["", "## Watchlist (1 Upvote)", ""])
    if watchlist:
        lines.append("| Author | Sources | Last Seen | Note |")
        lines.append("| --- | --- | --- | --- |")
        for e in watchlist:
            sources_str = ", ".join(sorted(e["sources"])) or "—"
            note_str = e["notes"][-1] if e["notes"] else "—"
            lines.append(
                f"| {_escape_cell(e['name'])} | {_escape_cell(sources_str)} | "
                f"{e['last_seen'] or '—'} | {_escape_cell(note_str)} |"
            )
    else:
        lines.append("_None yet._")

    lines.extend(["", manual_tail.rstrip(), ""])
    people_path.write_text("\n".join(lines), encoding="utf-8")


def cmd_run(args: argparse.Namespace) -> int:
    digest_date = args.date or datetime.now(tz=DEFAULT_TZ).strftime("%Y-%m-%d")
    sources = load_feeds_config(FEEDS_PATH)
    taste_md = TASTE_PATH.read_text(encoding="utf-8")
    people_md = PEOPLE_PATH.read_text(encoding="utf-8") if PEOPLE_PATH.exists() else ""
    seen_urls = load_seen_urls(SEEN_PATH)

    print(f"Fetching {len(sources)} sources (window: last {args.hours}h)...", file=sys.stderr)
    all_candidates, stats = fetch_all_candidates(sources, hours=args.hours)
    for src_name, count in stats.items():
        status = f"{count} items" if count >= 0 else "FAILED"
        print(f"  - {src_name}: {status}", file=sys.stderr)

    fresh = dedupe_and_cap_candidates(
        all_candidates, seen_urls=seen_urls, max_candidates=args.max_candidates
    )
    print(
        f"Fetched {len(all_candidates)} total items; {len(fresh)} unseen candidates after dedupe.",
        file=sys.stderr,
    )

    if not fresh:
        print("No new unseen candidates found in window; skipping digest generation.")
        return 0

    api_key = _get_gemini_api_key()
    use_mock = bool(args.mock)
    if not use_mock and not api_key:
        print(
            "Error: GEMINI_API_KEY is not set. Export GEMINI_API_KEY or pass --mock for a local test run.",
            file=sys.stderr,
        )
        return 1

    if use_mock:
        items = rerank_mock(fresh)
        model_label = "mock-heuristic"
    else:
        model = args.model or os.environ.get("GEMINI_MODEL", DEFAULT_MODEL)
        thinking = (
            args.thinking_level or os.environ.get("GEMINI_THINKING_LEVEL", DEFAULT_THINKING_LEVEL)
        ).upper()
        print(f"Reranking {len(fresh)} candidates with {model} (thinking={thinking})...", file=sys.stderr)
        items = rerank_with_gemini(
            fresh,
            taste_md,
            people_md,
            api_key=api_key,
            model=model,
            thinking_level=thinking,
        )
        model_label = f"{model} ({thinking})"

    if not items:
        print("Scorer returned 0 items; skipping digest write.", file=sys.stderr)
        return 1

    markdown = format_digest_markdown(
        items,
        digest_date=digest_date,
        hours=args.hours,
        total_fetched=len(all_candidates),
        fresh_candidates=len(fresh),
        model_label=model_label,
    )

    if args.dry_run:
        print(markdown)
        print("[dry-run] Skipped writing digest, seen.jsonl, and Telegram.", file=sys.stderr)
        return 0

    DIGESTS_DIR.mkdir(parents=True, exist_ok=True)
    digest_path = DIGESTS_DIR / f"{digest_date}.md"
    digest_path.write_text(markdown, encoding="utf-8")

    now_iso = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    seen_records = [
        {
            "date": digest_date,
            "recorded_at": now_iso,
            "rank": item.rank,
            "title": item.title,
            "author": item.author,
            "source": item.source,
            "url": item.url,
            "normalized_url": normalize_url(item.url),
            "score": item.score,
            "category": item.category,
            "is_wildcard": item.is_wildcard,
        }
        for item in items
    ]
    append_jsonl(SEEN_PATH, seen_records)
    if DOCS_DIR.exists():
        write_ui_data()
    print(f"Saved {digest_path.relative_to(REPO_ROOT)} and appended {len(seen_records)} URLs to seen.jsonl.")

    bot_token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if bot_token and chat_id and not args.no_telegram:
        tg_msg = format_telegram_html(items, digest_date=digest_date)
        send_telegram_message(tg_msg, bot_token=bot_token, chat_id=chat_id)
        print("Sent digest to Telegram.")

    return 0


def log_ratings(
    digest_date: str | None, ratings_to_log: list[tuple[int, str, str]]
) -> list[dict[str, Any]]:
    digest_path = find_digest_path(digest_date)
    resolved_date = digest_path.stem
    items = parse_digest_markdown(digest_path)
    if not items:
        raise ValueError(f"No numbered items found in {digest_path}")
    by_rank = {item.rank: item for item in items}

    now_iso = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    records: list[dict[str, Any]] = []
    for rank, rating, note in ratings_to_log:
        rating_norm = rating.strip().lower()
        if rating_norm not in ("+", "-", "skip"):
            raise ValueError(f"Invalid rating '{rating}' for rank {rank}; expected '+', '-', or 'skip'.")
        item = by_rank.get(rank)
        if item is None:
            print(f"[warn] rank {rank} not found in {digest_path.name}; skipping.", file=sys.stderr)
            continue
        records.append(
            {
                "timestamp": now_iso,
                "digest_date": resolved_date,
                "rank": item.rank,
                "rating": rating_norm,
                "note": " ".join(note.split()),
                "title": item.title,
                "author": item.author,
                "source": item.source,
                "url": item.url,
                "category": item.category,
                "score": item.score,
            }
        )

    if not records:
        return []

    append_jsonl(FEEDBACK_PATH, records)
    update_people_md(FEEDBACK_PATH, PEOPLE_PATH)
    if DOCS_DIR.exists():
        write_ui_data()
    return records


def cmd_rate(args: argparse.Namespace) -> int:
    digest_path = find_digest_path(args.date)
    digest_date = digest_path.stem
    items = parse_digest_markdown(digest_path)
    if not items:
        print(f"No numbered items found in {digest_path}", file=sys.stderr)
        return 1

    ratings_to_log: list[tuple[int, str, str]] = []
    if args.ratings:
        ratings_to_log = parse_ratings_arg(args.ratings)
    else:
        print(f"Rating digest: {digest_path.relative_to(REPO_ROOT)}")
        print("Enter `+ [note]`, `- [note]`, `skip [note]`, or press Enter to skip.\n")
        for item in items:
            print(f"{item.rank}. {item.title} ({item.author} — {item.source}) [{item.score}/10]")
            print(f"   {item.url}")
            raw = input("   Rating [+ / - / skip] + optional note: ").strip()
            if not raw:
                ratings_to_log.append((item.rank, "skip", ""))
                continue
            m = re.match(r"^(\+|-|skip\b)(?:\s+(.*))?$", raw, flags=re.IGNORECASE)
            if not m:
                print("   [warn] unrecognized rating, recording as skip.")
                ratings_to_log.append((item.rank, "skip", raw))
                continue
            ratings_to_log.append((item.rank, m.group(1).lower(), " ".join((m.group(2) or "").split())))

    records = log_ratings(digest_date, ratings_to_log)
    if not records:
        print("No valid ratings recorded.", file=sys.stderr)
        return 1

    print(f"Logged {len(records)} rating(s) to feedback.jsonl and updated people.md.")
    return 0


def _recent_feedback(days: int) -> list[dict[str, Any]]:
    cutoff = datetime.now(tz=timezone.utc) - timedelta(days=days)
    recent: list[dict[str, Any]] = []
    for row in read_jsonl(FEEDBACK_PATH):
        ts_raw = str(row.get("timestamp") or "")
        try:
            ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if ts >= cutoff:
            recent.append(row)
    return recent


def _calibrate_with_gemini(
    *,
    recent: list[dict[str, Any]],
    taste_md: str,
    feeds_yaml: str,
    people_md: str,
    api_key: str,
    model: str,
    thinking_level: str,
) -> dict[str, Any]:
    schema = {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "proposed_taste_md": {
                "type": "string",
                "description": (
                    "Full revised contents of taste.md making only minimal, high-leverage edits "
                    "justified by the recent feedback. Keep unchanged sections verbatim."
                ),
            },
            "author_suggestions": {
                "type": "array",
                "items": {"type": "string"},
            },
            "feed_suggestions": {
                "type": "array",
                "items": {"type": "string"},
            },
        },
        "required": ["summary", "proposed_taste_md", "author_suggestions", "feed_suggestions"],
        "additionalProperties": False,
    }

    system_prompt = (
        "You calibrate a personal discovery radar rubric (taste.md) from the last 7 days of feedback.\n"
        "Rules:\n"
        "- Propose only minimal, surgical updates to taste.md backed by explicit user feedback.\n"
        "- Preserve the overall structure and Output Contract of taste.md.\n"
        "- Suggest recurring '+' authors to follow directly and noisy sources to tighten or prune.\n"
        "- Be concise and concrete."
    )

    user_prompt = (
        "## Current taste.md\n"
        f"{taste_md}\n\n"
        "## Current feeds.yaml\n"
        f"{feeds_yaml}\n\n"
        "## Current people.md\n"
        f"{people_md}\n\n"
        f"## Recent Feedback ({len(recent)} ratings)\n"
        f"{json.dumps(recent, ensure_ascii=False, indent=2)}\n"
    )

    return _gemini_generate_json(
        api_key=api_key,
        model=model,
        thinking_level=thinking_level,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        json_schema=schema,
    )


def _calibrate_heuristic(recent: list[dict[str, Any]], taste_md: str) -> dict[str, Any]:
    plus_notes = [r["note"] for r in recent if r.get("rating") == "+" and r.get("note")]
    minus_notes = [r["note"] for r in recent if r.get("rating") == "-" and r.get("note")]

    author_up: dict[str, int] = defaultdict(int)
    source_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"+": 0, "-": 0, "skip": 0})
    for r in recent:
        rating = r.get("rating", "skip")
        source = r.get("source", "Unknown")
        if rating in ("+", "-", "skip"):
            source_stats[source][rating] += 1
        if rating == "+" and r.get("author"):
            author_up[str(r["author"])] += 1

    proposed_lines = taste_md.splitlines()
    if plus_notes:
        idx = next(
            (i for i, line in enumerate(proposed_lines) if line.startswith("## Hard Penalties")),
            len(proposed_lines),
        )
        insert_at = max(0, idx - 1)
        proposed_lines.insert(
            insert_at,
            f"- **Recent positive signal (from feedback):** {'; '.join(plus_notes[:3])}.",
        )
    if minus_notes:
        idx = next(
            (i for i, line in enumerate(proposed_lines) if line.startswith("## Output Contract")),
            len(proposed_lines),
        )
        insert_at = max(0, idx - 1)
        proposed_lines.insert(
            insert_at,
            f"- **Recent negative signal (from feedback):** {'; '.join(minus_notes[:3])}.",
        )

    author_suggestions = [
        f"Promote {author} ({count}x `+` in window) — check if they have a personal blog/RSS feed."
        for author, count in sorted(author_up.items(), key=lambda x: -x[1])
        if count >= 2
    ] or ["Keep rating digests to surface authors with 2+ upvotes."]

    feed_suggestions: list[str] = []
    for src, counts in sorted(source_stats.items()):
        if counts["-"] >= 2 and counts["-"] > counts["+"]:
            feed_suggestions.append(
                f"Review {src} ({counts['+']}+ / {counts['-']}-): consider raising filters or pruning."
            )
        elif counts["+"] >= 2 and counts["-"] == 0:
            feed_suggestions.append(
                f"{src} is high-signal ({counts['+']}+ / 0-): look for sibling feeds in the same niche."
            )
    if not feed_suggestions:
        feed_suggestions.append("No feed changes warranted yet from current sample size.")

    return {
        "summary": "Heuristic calibration (set GEMINI_API_KEY for LLM-synthesized diff).",
        "proposed_taste_md": "\n".join(proposed_lines).rstrip() + "\n",
        "author_suggestions": author_suggestions,
        "feed_suggestions": feed_suggestions,
    }


def cmd_calibrate(args: argparse.Namespace) -> int:
    recent = _recent_feedback(days=args.days)
    if not recent:
        print(
            f"No feedback entries found in the last {args.days} days ({FEEDBACK_PATH.name}). "
            "Run `uv run python run_digest.py rate` first."
        )
        return 0

    counts = {"+": 0, "-": 0, "skip": 0}
    for r in recent:
        rating = str(r.get("rating") or "skip")
        counts[rating] = counts.get(rating, 0) + 1

    taste_md = TASTE_PATH.read_text(encoding="utf-8")
    feeds_yaml = FEEDS_PATH.read_text(encoding="utf-8") if FEEDS_PATH.exists() else ""
    people_md = PEOPLE_PATH.read_text(encoding="utf-8") if PEOPLE_PATH.exists() else ""

    api_key = _get_gemini_api_key()
    if api_key and not args.mock:
        model = args.model or os.environ.get("GEMINI_MODEL", DEFAULT_MODEL)
        thinking = (
            args.thinking_level or os.environ.get("GEMINI_THINKING_LEVEL", DEFAULT_THINKING_LEVEL)
        ).upper()
        result = _calibrate_with_gemini(
            recent=recent,
            taste_md=taste_md,
            feeds_yaml=feeds_yaml,
            people_md=people_md,
            api_key=api_key,
            model=model,
            thinking_level=thinking,
        )
    else:
        result = _calibrate_heuristic(recent, taste_md)

    proposed = result["proposed_taste_md"].rstrip() + "\n"
    diff_lines = list(
        difflib.unified_diff(
            taste_md.splitlines(keepends=True),
            proposed.splitlines(keepends=True),
            fromfile="a/taste.md",
            tofile="b/taste.md",
        )
    )

    print(
        f"# Calibration Report (last {args.days} days: "
        f"{counts['+']}+ / {counts['-']}- / {counts['skip']} skip)\n"
    )
    print(result["summary"])
    print("\n## Proposed Unified Diff for taste.md (review-only; not applied)\n")
    if diff_lines:
        print("```diff")
        print("".join(diff_lines).rstrip())
        print("```")
    else:
        print("_No changes proposed for taste.md._")

    print("\n## Author Suggestions")
    for s in result.get("author_suggestions") or []:
        print(f"- {s}")

    print("\n## Feed Suggestions")
    for s in result.get("feed_suggestions") or []:
        print(f"- {s}")

    return 0


def build_ui_data() -> dict[str, Any]:
    """Compile digests, feedback, people, taste, and sources into docs/data.json."""
    feedback_rows = read_jsonl(FEEDBACK_PATH)
    latest_feedback: dict[tuple[str, int], dict[str, Any]] = {}
    author_stats: dict[str, dict[str, Any]] = {}

    for row in feedback_rows:
        d_date = str(row.get("digest_date") or "")
        rank = row.get("rank")
        rating = str(row.get("rating") or "").strip().lower()
        if d_date and isinstance(rank, int) and rating in ("+", "-", "skip"):
            latest_feedback[(d_date, rank)] = {
                "rating": rating,
                "note": str(row.get("note") or ""),
                "timestamp": str(row.get("timestamp") or ""),
            }

        if rating in ("+", "-"):
            author = str(row.get("author") or "").strip()
            if author and author.lower() not in ("unknown", "hn submitter"):
                key = author.lower()
                entry = author_stats.setdefault(
                    key,
                    {
                        "name": author,
                        "sources": set(),
                        "up": 0,
                        "down": 0,
                        "last_seen": "",
                        "notes": [],
                    },
                )
                if row.get("source"):
                    entry["sources"].add(str(row["source"]).strip())
                if rating == "+":
                    entry["up"] += 1
                else:
                    entry["down"] += 1
                if d_date > entry["last_seen"]:
                    entry["last_seen"] = d_date
                note = str(row.get("note") or "").strip()
                if note and rating == "+" and note not in entry["notes"]:
                    entry["notes"].append(note)

    digests: list[dict[str, Any]] = []
    total_items = 0
    if DIGESTS_DIR.exists():
        for md_path in sorted(DIGESTS_DIR.glob("*.md"), reverse=True):
            raw_text = md_path.read_text(encoding="utf-8")
            meta_line = ""
            for line in raw_text.splitlines()[1:6]:
                s = line.strip()
                if s.startswith("_") and s.endswith("_"):
                    meta_line = s.strip("_")
                    break
            items = parse_digest_markdown(md_path)
            total_items += len(items)
            serialized_items = []
            for item in items:
                fb = latest_feedback.get((md_path.stem, item.rank))
                serialized_items.append(
                    {
                        "rank": item.rank,
                        "title": item.title,
                        "author": item.author,
                        "source": item.source,
                        "url": item.url,
                        "score": item.score,
                        "category": item.category,
                        "is_wildcard": item.is_wildcard,
                        "why_it_passed": item.why_it_passed,
                        "feedback": fb,
                    }
                )
            digests.append(
                {
                    "date": md_path.stem,
                    "meta": meta_line,
                    "items": serialized_items,
                }
            )

    def _serialize_author(e: dict[str, Any]) -> dict[str, Any]:
        return {
            "name": e["name"],
            "sources": sorted(e["sources"]),
            "up": e["up"],
            "down": e["down"],
            "last_seen": e["last_seen"],
            "notes": e["notes"][-3:],
        }

    recurring = [
        _serialize_author(e)
        for e in sorted(
            [e for e in author_stats.values() if e["up"] >= 2],
            key=lambda x: (-x["up"], x["down"], x["name"].lower()),
        )
    ]
    watchlist = [
        _serialize_author(e)
        for e in sorted(
            [e for e in author_stats.values() if e["up"] == 1],
            key=lambda x: (x["last_seen"], x["name"].lower()),
            reverse=True,
        )
    ]

    rating_counts = {"+": 0, "-": 0, "skip": 0}
    for fb in latest_feedback.values():
        rating_counts[fb["rating"]] = rating_counts.get(fb["rating"], 0) + 1

    sources = load_feeds_config(FEEDS_PATH) if FEEDS_PATH.exists() else []
    taste_md = TASTE_PATH.read_text(encoding="utf-8") if TASTE_PATH.exists() else ""

    return {
        "generated_at": datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repo": "shi70/news-radar",
        "stats": {
            "total_digests": len(digests),
            "total_items": total_items,
            "total_rated": len(latest_feedback),
            "up": rating_counts["+"],
            "down": rating_counts["-"],
            "skip": rating_counts["skip"],
        },
        "digests": digests,
        "people": {
            "recurring": recurring,
            "watchlist": watchlist,
        },
        "sources": sources,
        "taste_md": taste_md,
    }


def write_ui_data(output_path: Path = UI_DATA_PATH) -> dict[str, Any]:
    payload = build_ui_data()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return payload


def cmd_build_ui(_args: argparse.Namespace) -> int:
    payload = write_ui_data(UI_DATA_PATH)
    print(
        f"Built {UI_DATA_PATH.relative_to(REPO_ROOT)} "
        f"({payload['stats']['total_digests']} digest(s), {payload['stats']['total_rated']} rated item(s))."
    )
    return 0


class _RadarHTTPHandler(http.server.SimpleHTTPRequestHandler):
    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] == "/api/data":
            self._send_json(200, build_ui_data())
            return
        super().do_GET()

    def do_POST(self) -> None:
        if self.path.split("?", 1)[0] != "/api/rate":
            self._send_json(404, {"error": "Not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            body = json.loads(raw)
            digest_date = str(body.get("date") or "").strip() or None
            entries = body.get("ratings") or []
            if not isinstance(entries, list) or not entries:
                self._send_json(400, {"error": "Provide a non-empty 'ratings' list."})
                return
            parsed: list[tuple[int, str, str]] = []
            for entry in entries:
                rank = int(entry["rank"])
                rating = str(entry["rating"])
                note = str(entry.get("note") or "")
                parsed.append((rank, rating, note))
            saved = log_ratings(digest_date, parsed)
            self._send_json(
                200,
                {
                    "ok": True,
                    "saved": len(saved),
                    "data": build_ui_data(),
                },
            )
        except Exception as exc:
            self._send_json(400, {"error": str(exc)})


def cmd_serve(args: argparse.Namespace) -> int:
    if not DOCS_DIR.exists():
        print(f"Error: {DOCS_DIR} not found.", file=sys.stderr)
        return 1
    write_ui_data(UI_DATA_PATH)
    handler = functools.partial(_RadarHTTPHandler, directory=str(DOCS_DIR))
    server = http.server.ThreadingHTTPServer((args.host, args.port), handler)
    print(f"Serving news-radar UI at http://{args.host}:{args.port} (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_digest.py",
        description="Minimal, zero-database personal discovery radar CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Fetch feeds, dedupe, rerank, save digest, and notify.")
    p_run.add_argument("--hours", type=int, default=48, help="Lookback window in hours (default: 48).")
    p_run.add_argument("--date", type=str, default=None, help="Override digest date (YYYY-MM-DD).")
    p_run.add_argument(
        "--model",
        type=str,
        default=None,
        help=f"Gemini model ID (default: env GEMINI_MODEL or '{DEFAULT_MODEL}').",
    )
    p_run.add_argument(
        "--thinking-level",
        type=str,
        default=None,
        choices=VALID_THINKING_LEVELS,
        help=f"Gemini thinking level (default: env GEMINI_THINKING_LEVEL or '{DEFAULT_THINKING_LEVEL}').",
    )
    p_run.add_argument(
        "--max-candidates",
        type=int,
        default=80,
        help="Max unseen candidates passed to the single rerank call (default: 80).",
    )
    p_run.add_argument(
        "--mock",
        action="store_true",
        help="Use deterministic local heuristic scorer instead of calling Gemini.",
    )
    p_run.add_argument(
        "--dry-run",
        action="store_true",
        help="Print digest to stdout without writing digests/, seen.jsonl, or sending Telegram.",
    )
    p_run.add_argument(
        "--no-telegram",
        action="store_true",
        help="Skip Telegram delivery even if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set.",
    )
    p_run.set_defaults(func=cmd_run)

    p_rate = sub.add_parser("rate", help="Log +/-/skip ratings and update people.md.")
    p_rate.add_argument("--date", type=str, default=None, help="Digest date to rate (default: latest).")
    p_rate.add_argument(
        "--ratings",
        type=str,
        default=None,
        help='Non-interactive ratings, e.g. "1:+ great math,3:- fluff,2:skip".',
    )
    p_rate.set_defaults(func=cmd_rate)

    p_cal = sub.add_parser("calibrate", help="Propose taste.md diff from recent feedback.jsonl.")
    p_cal.add_argument("--days", type=int, default=7, help="Lookback window in days (default: 7).")
    p_cal.add_argument("--model", type=str, default=None, help="Override Gemini model ID.")
    p_cal.add_argument(
        "--thinking-level",
        type=str,
        default=None,
        choices=VALID_THINKING_LEVELS,
        help="Override Gemini thinking level.",
    )
    p_cal.add_argument(
        "--mock",
        action="store_true",
        help="Force deterministic heuristic calibration without calling Gemini.",
    )
    p_cal.set_defaults(func=cmd_calibrate)

    p_ui = sub.add_parser("build-ui", help="Compile digests, feedback, and people into docs/data.json.")
    p_ui.set_defaults(func=cmd_build_ui)

    p_serve = sub.add_parser("serve", help="Serve the news-radar web UI locally with live rating saves.")
    p_serve.add_argument("--host", type=str, default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    p_serve.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765).")
    p_serve.set_defaults(func=cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
