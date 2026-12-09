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
import hashlib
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
QUEUE_PATH = REPO_ROOT / "reading_queue.jsonl"
LEARNING_QUEUE_MD_PATH = REPO_ROOT / "learning_queue.md"
DIGESTS_DIR = REPO_ROOT / "digests"
DOCS_DIR = REPO_ROOT / "docs"
UI_DATA_PATH = DOCS_DIR / "data.json"

DEFAULT_MODEL = "gemini-4-neon"
DEFAULT_THINKING_LEVEL = "MEDIUM"
VALID_THINKING_LEVELS = ("LOW", "MEDIUM", "HIGH", "XHIGH")
DEFAULT_GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_TZ = ZoneInfo("America/New_York")
MAX_ITEMS_PER_DAY = 10
PRIMARY_SLOTS = 8
WILDCARD_SLOTS = 2
PRUNE_MIN_RATED = 5
PRUNE_MAX_SIGNAL_RATE = 0.15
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

    max_items = int(source_cfg.get("max_items") or 0)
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
        if max_items and len(candidates) >= max_items:
            break
    return candidates


def _fetch_lobsters_source(
    client: httpx.Client, source_cfg: dict[str, Any], cutoff: datetime
) -> list[Candidate]:
    name = source_cfg["name"]
    url = source_cfg["url"]
    min_score = int(source_cfg.get("min_score", 15))
    max_items = int(source_cfg.get("max_items") or 20)
    category_hint = str(source_cfg.get("category_hint", "Mixed"))

    resp = client.get(url)
    resp.raise_for_status()
    rows = resp.json()
    if not isinstance(rows, list):
        return []

    candidates: list[Candidate] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        score = int(row.get("score") or 0)
        if score < min_score:
            continue
        created_raw = str(row.get("created_at") or "")
        try:
            published_at = datetime.fromisoformat(created_raw.replace("Z", "+00:00")).astimezone(timezone.utc)
        except ValueError:
            continue
        if published_at < cutoff:
            continue

        title = str(row.get("title") or "").strip()
        short_id = str(row.get("short_id") or "").strip()
        item_url = str(row.get("url") or (f"https://lobste.rs/s/{short_id}" if short_id else "")).strip()
        if not title or not item_url:
            continue
        submitter = str(row.get("submitter_user") or "Lobsters").strip()
        tags = ", ".join(str(t) for t in (row.get("tags") or []))
        comments = int(row.get("comment_count") or 0)
        desc = strip_html(str(row.get("description") or ""), max_chars=260)
        summary = f"Lobsters score: {score}, comments: {comments}, tags: [{tags}]."
        if desc:
            summary = f"{summary} {desc}"

        candidates.append(
            Candidate(
                title=title,
                url=item_url,
                normalized_url=normalize_url(item_url),
                author=submitter,
                source=name,
                published_at=published_at,
                summary=summary,
                category_hint=category_hint,
            )
        )
        if len(candidates) >= max_items:
            break
    return candidates


def _fetch_hf_papers_source(
    client: httpx.Client, source_cfg: dict[str, Any], cutoff: datetime
) -> list[Candidate]:
    name = source_cfg["name"]
    url = source_cfg["url"]
    min_upvotes = int(source_cfg.get("min_upvotes", 15))
    max_items = int(source_cfg.get("max_items") or 20)
    category_hint = str(source_cfg.get("category_hint", "AI & Agents"))

    resp = client.get(url)
    resp.raise_for_status()
    rows = resp.json()
    if not isinstance(rows, list):
        return []

    candidates: list[Candidate] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        paper = row.get("paper") or {}
        if not isinstance(paper, dict):
            continue
        upvotes = int(paper.get("upvotes") or 0)
        if upvotes < min_upvotes:
            continue
        ts_raw = str(paper.get("submittedOnDailyAt") or row.get("publishedAt") or paper.get("publishedAt") or "")
        try:
            published_at = datetime.fromisoformat(ts_raw.replace("Z", "+00:00")).astimezone(timezone.utc)
        except ValueError:
            continue
        if published_at < cutoff:
            continue

        paper_id = str(paper.get("id") or "").strip()
        title = " ".join(str(row.get("title") or paper.get("title") or "").split())
        if not paper_id or not title:
            continue
        item_url = f"https://huggingface.co/papers/{paper_id}"

        authors_raw = paper.get("authors") or []
        names = [str(a.get("name") or "").strip() for a in authors_raw if isinstance(a, dict) and a.get("name")]
        org = (paper.get("organization") or row.get("organization") or {})
        org_name = str(org.get("fullname") or org.get("name") or "").strip() if isinstance(org, dict) else ""
        if names:
            author = ", ".join(names[:2]) + (" et al." if len(names) > 2 else "")
            if org_name:
                author = f"{author} ({org_name})"
        else:
            author = org_name or "Hugging Face Papers"

        ai_summary = strip_html(str(paper.get("ai_summary") or row.get("summary") or paper.get("summary") or ""), max_chars=360)
        gh_repo = str(paper.get("githubRepo") or "").strip()
        summary = f"HF Daily Papers upvotes: {upvotes}. {ai_summary}"
        if gh_repo:
            summary += f" Code: {gh_repo}"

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
            )
        )
    candidates.sort(key=lambda c: c.published_at, reverse=True)
    return candidates[:max_items]


def _batch_x_handle_queries(handles: list[str], max_query_len: int = 480) -> list[str]:
    """Pack X handles into `(from:a OR from:b ...) -is:retweet -is:reply` queries under 512 chars."""
    clean = [h.strip().lstrip("@") for h in handles if h and h.strip()]
    suffix = ") -is:retweet -is:reply"
    prefix = "("
    queries: list[str] = []
    current: list[str] = []

    for handle in clean:
        term = f"from:{handle}"
        candidate = prefix + " OR ".join(current + [term]) + suffix
        if current and len(candidate) > max_query_len:
            queries.append(prefix + " OR ".join(current) + suffix)
            current = [term]
        else:
            current.append(term)
    if current:
        queries.append(prefix + " OR ".join(current) + suffix)
    return queries


def _parse_x_tweets(
    payload: dict[str, Any],
    source_cfg: dict[str, Any],
    cutoff: datetime,
) -> list[Candidate]:
    name = str(source_cfg.get("name") or "X")
    category_hint = str(source_cfg.get("category_hint", "Mixed"))
    min_likes = int(source_cfg.get("min_likes", 0))
    min_bookmarks = int(source_cfg.get("min_bookmarks", 0))
    min_text_len = int(source_cfg.get("min_text_len", 40))

    users_by_id: dict[str, dict[str, Any]] = {}
    for u in (payload.get("includes") or {}).get("users") or []:
        if isinstance(u, dict) and u.get("id"):
            users_by_id[str(u["id"])] = u

    candidates: list[Candidate] = []
    for tweet in payload.get("data") or []:
        if not isinstance(tweet, dict):
            continue
        created_raw = str(tweet.get("created_at") or "")
        try:
            published_at = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if published_at < cutoff:
            continue

        metrics = tweet.get("public_metrics") or {}
        likes = int(metrics.get("like_count") or 0)
        bookmarks = int(metrics.get("bookmark_count") or 0)
        retweets = int(metrics.get("retweet_count") or 0)
        replies = int(metrics.get("reply_count") or 0)
        if likes < min_likes or bookmarks < min_bookmarks:
            continue

        note_tweet = tweet.get("note_tweet") or {}
        full_text = str(note_tweet.get("text") or tweet.get("text") or "").strip()

        # Expand t.co links using entities.urls for readable summaries and linked references.
        expanded_links: list[str] = []
        url_entities = (
            (note_tweet.get("entities") or {}).get("urls")
            or (tweet.get("entities") or {}).get("urls")
            or []
        )
        for u_ent in url_entities:
            if not isinstance(u_ent, dict):
                continue
            short_u = str(u_ent.get("url") or "")
            exp_u = str(u_ent.get("expanded_url") or "")
            if short_u and exp_u:
                full_text = full_text.replace(short_u, exp_u)
                if "x.com/" not in exp_u and "twitter.com/" not in exp_u and "pic.twitter.com" not in exp_u:
                    expanded_links.append(exp_u)

        clean_text = " ".join(html.unescape(full_text).split())
        if len(clean_text) < min_text_len:
            continue

        user = users_by_id.get(str(tweet.get("author_id") or ""), {})
        username = str(user.get("username") or "").strip()
        display_name = str(user.get("name") or "").strip()
        if display_name and username:
            author = f"{display_name} (@{username})"
        elif username:
            author = f"@{username}"
        else:
            author = str(source_cfg.get("default_author") or "X Author")

        tweet_id = str(tweet.get("id") or "").strip()
        if not tweet_id:
            continue
        tweet_url = (
            f"https://x.com/{username}/status/{tweet_id}"
            if username
            else f"https://x.com/i/web/status/{tweet_id}"
        )

        # Build crisp title from opening sentence/clause without raw trailing URLs.
        title_text = re.sub(r"https?://\S+", "", clean_text).strip()
        first_sentence = re.split(r"(?<=[.!?])\s+|\n", title_text, maxsplit=1)[0].strip()
        title = (first_sentence or title_text or f"Post by {author}")[:130].rstrip()
        if len(title) == 130:
            title += "…"

        summary = (
            f"X metrics: {likes} likes, {bookmarks} bookmarks, {retweets} RTs, {replies} replies. "
            f"{clean_text[:420]}"
        )
        if expanded_links:
            summary += f" Links: {', '.join(expanded_links[:2])}"

        candidates.append(
            Candidate(
                title=title,
                url=tweet_url,
                normalized_url=normalize_url(tweet_url),
                author=author,
                source=name,
                published_at=published_at,
                summary=summary,
                category_hint=category_hint,
            )
        )
    return candidates


def _fetch_x_source(
    client: httpx.Client, source_cfg: dict[str, Any], cutoff: datetime, bearer_token: str
) -> list[Candidate]:
    api_base = os.environ.get("X_API_BASE", "https://api.x.com/2").rstrip("/")
    max_results = max(10, min(100, int(source_cfg.get("max_results", 50))))
    common_params = {
        "tweet.fields": "created_at,public_metrics,author_id,entities,note_tweet",
        "expansions": "author_id",
        "user.fields": "name,username",
        "max_results": str(max_results),
    }
    headers = {"Authorization": f"Bearer {bearer_token}"}

    # X /tweets/search/recent only accepts start_time within the last 7 days.
    min_recent_start = datetime.now(tz=timezone.utc) - timedelta(days=6, hours=23, minutes=50)
    effective_start = max(cutoff, min_recent_start)
    start_iso = effective_start.strftime("%Y-%m-%dT%H:%M:%SZ")

    candidates: list[Candidate] = []
    list_id = str(source_cfg.get("list_id") or "").strip()
    if list_id:
        resp = client.get(
            f"{api_base}/lists/{list_id}/tweets",
            headers=headers,
            params=common_params,
        )
        resp.raise_for_status()
        candidates.extend(_parse_x_tweets(resp.json(), source_cfg, cutoff))
        return candidates

    queries: list[str] = []
    if source_cfg.get("query"):
        queries.append(str(source_cfg["query"]).strip())
    elif source_cfg.get("handles"):
        queries.extend(_batch_x_handle_queries(list(source_cfg["handles"])))
    else:
        raise ValueError(f"X source '{source_cfg.get('name')}' requires 'handles', 'list_id', or 'query'.")

    for q in queries:
        params = {**common_params, "query": q, "start_time": start_iso}
        resp = client.get(f"{api_base}/tweets/search/recent", headers=headers, params=params)
        resp.raise_for_status()
        candidates.extend(_parse_x_tweets(resp.json(), source_cfg, cutoff))
    return candidates


def fetch_all_candidates(
    sources: list[dict[str, Any]], hours: int
) -> tuple[list[Candidate], dict[str, int]]:
    cutoff = datetime.now(tz=timezone.utc) - timedelta(hours=hours)
    all_candidates: list[Candidate] = []
    stats: dict[str, int] = {}
    x_bearer = (os.environ.get("X_BEARER_TOKEN") or "").strip()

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
                elif src_type == "lobsters":
                    items = _fetch_lobsters_source(client, src, cutoff)
                elif src_type == "hf_papers":
                    items = _fetch_hf_papers_source(client, src, cutoff)
                elif src_type in ("rss", "atom", "youtube"):
                    items = _fetch_rss_source(client, src, cutoff)
                elif src_type == "x":
                    if not x_bearer:
                        stats[src_name] = -2
                        continue
                    items = _fetch_x_source(client, src, cutoff, x_bearer)
                else:
                    print(f"[warn] unsupported source type '{src_type}' for {src_name}", file=sys.stderr)
                    continue
                stats[src_name] = len(items)
                all_candidates.extend(items)
            except Exception as exc:
                stats[src_name] = -1
                print(f"[warn] failed fetching {src_name} ({src.get('url') or src_type}): {exc}", file=sys.stderr)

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

    # Preserve non-HN sources first and cap HN when other sources exist so every aggregator gets evaluated.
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
    if curated:
        hn = hn[:35]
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
    taste_memory: dict[str, Any] | None = None,
) -> list[DigestItem]:
    target_count = min(MAX_ITEMS_PER_DAY, len(candidates))
    schema = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "description": (
                    f"Up to {target_count} selected items (hard cap {MAX_ITEMS_PER_DAY}: up to {PRIMARY_SLOTS} "
                    f"high-alignment + {WILDCARD_SLOTS} wild cards from adjacent or contrarian domains)."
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
        "You are a ruthlessly selective research editor and personalized recommendation engine "
        "curating a daily discovery radar.\n"
        "Follow taste.md and the user's Learned Taste Memory strictly:\n"
        f"- Hard cap: at most {MAX_ITEMS_PER_DAY} items (aim for {PRIMARY_SLOTS} high-alignment items "
        f"+ {WILDCARD_SLOTS} wild cards from adjacent or contrarian domains when candidates permit).\n"
        "- Treat manually clipped links, '+' upvotes, and evening-session takeaways as strong positive "
        "taste exemplars; treat '-' ratings as negative patterns to actively avoid.\n"
        "- Draw across multiple sources and aggregators (not just Hacker News) whenever strong candidates exist, "
        "avoiding more than 4 items from any single aggregator unless others are weak.\n"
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

    memory_block = ""
    if taste_memory and any(taste_memory.values()):
        memory_block = (
            "## Learned Taste Memory (recent manual clips, upvotes, dislikes, and evening takeaways)\n"
            f"{json.dumps(taste_memory, ensure_ascii=False, indent=2)}\n\n"
        )

    user_prompt = (
        "## taste.md\n"
        f"{taste_md.strip()}\n\n"
        "## people.md (previously upvoted voices, if any)\n"
        f"{people_md.strip()}\n\n"
        f"{memory_block}"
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

    # Put high-alignment items first (by score desc), wild cards last.
    primary = sorted([i for i in picked if not i.is_wildcard], key=lambda x: x.score, reverse=True)
    wildcards = sorted([i for i in picked if i.is_wildcard], key=lambda x: x.score, reverse=True)
    ordered = (
        primary[:PRIMARY_SLOTS]
        + wildcards[:WILDCARD_SLOTS]
        + primary[PRIMARY_SLOTS:]
        + wildcards[WILDCARD_SLOTS:]
    )[:MAX_ITEMS_PER_DAY]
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
        if source_counts[src] >= 3 and len(primary_pool) > PRIMARY_SLOTS:
            continue
        selected_primary.append(row)
        source_counts[src] += 1
        if len(selected_primary) == PRIMARY_SLOTS:
            break

    # Pick up to WILDCARD_SLOTS wild cards, falling back to distinct runner-ups if needed.
    chosen_urls = {r[3].normalized_url for r in selected_primary}
    selected_wildcard: list[tuple[float, str, str, Candidate]] = []
    for row in wildcard_pool:
        if row[3].normalized_url not in chosen_urls:
            selected_wildcard.append(row)
            chosen_urls.add(row[3].normalized_url)
            if len(selected_wildcard) == WILDCARD_SLOTS:
                break
    if len(selected_wildcard) < WILDCARD_SLOTS:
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
                if len(selected_wildcard) == WILDCARD_SLOTS:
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
        if count >= 0:
            status = f"{count} items"
        elif count == -2:
            status = "skipped (X_BEARER_TOKEN not set)"
        else:
            status = "FAILED"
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
        taste_memory = build_taste_memory()
        items = rerank_with_gemini(
            fresh,
            taste_md,
            people_md,
            api_key=api_key,
            model=model,
            thinking_level=thinking,
            taste_memory=taste_memory,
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


class _PageMetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._in_title = False
        self.title_parts: list[str] = []
        self.meta: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = True
        elif t == "meta":
            attr_map = {k.lower(): (v or "").strip() for k, v in attrs if k}
            key = (attr_map.get("property") or attr_map.get("name") or "").lower()
            val = attr_map.get("content") or ""
            if key and val and key not in self.meta:
                self.meta[key] = val

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)


def fetch_url_metadata(url: str) -> dict[str, str]:
    """Best-effort fetch of page title, author, and site name for a clipped URL."""
    host = urlparse(url).netloc.removeprefix("www.") or "External"
    fallback = {"title": host, "author": host, "source": host}
    try:
        with httpx.Client(
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"},
            timeout=10.0,
            follow_redirects=True,
        ) as client:
            resp = client.get(url)
            resp.raise_for_status()
            snippet = resp.text[:120_000]
        parser = _PageMetaParser()
        parser.feed(snippet)
        title = (
            parser.meta.get("og:title")
            or parser.meta.get("twitter:title")
            or " ".join("".join(parser.title_parts).split())
            or host
        )
        author = (
            parser.meta.get("author")
            or parser.meta.get("article:author")
            or parser.meta.get("twitter:creator")
            or parser.meta.get("og:site_name")
            or host
        )
        source = parser.meta.get("og:site_name") or host
        return {
            "title": strip_html(title, max_chars=220) or host,
            "author": _clean_author_name(author.lstrip("@")) or host,
            "source": strip_html(source, max_chars=100) or host,
        }
    except Exception:
        return fallback


def make_item_id(url: str) -> str:
    norm = normalize_url(url) or url.strip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]


def reduce_reading_queue(queue_path: Path = QUEUE_PATH) -> dict[str, list[dict[str, Any]]]:
    """Reduce append-only reading_queue.jsonl into active and completed evening-session lists."""
    items: dict[str, dict[str, Any]] = {}
    for row in read_jsonl(queue_path):
        item_id = str(row.get("id") or "").strip()
        if not item_id:
            url = str(row.get("url") or "").strip()
            if not url:
                continue
            item_id = make_item_id(url)
        status = str(row.get("status") or "queued").strip().lower()
        ts = str(row.get("timestamp") or "")
        existing = items.get(item_id)
        if existing is None:
            existing = {
                "id": item_id,
                "title": str(row.get("title") or "").strip(),
                "url": str(row.get("url") or "").strip(),
                "normalized_url": str(row.get("normalized_url") or normalize_url(str(row.get("url") or ""))),
                "author": str(row.get("author") or "").strip(),
                "source": str(row.get("source") or "").strip(),
                "category": str(row.get("category") or "AI & Agents").strip(),
                "origin": str(row.get("origin") or "digest").strip(),
                "digest_date": str(row.get("digest_date") or "").strip(),
                "note": str(row.get("note") or "").strip(),
                "why_it_passed": str(row.get("why_it_passed") or "").strip(),
                "takeaway": str(row.get("takeaway") or "").strip(),
                "status": status,
                "queued_at": ts,
                "updated_at": ts,
                "completed_at": ts if status == "done" else "",
            }
            items[item_id] = existing
        else:
            for field in ("title", "url", "normalized_url", "author", "source", "category", "origin", "digest_date", "why_it_passed"):
                if row.get(field):
                    existing[field] = str(row[field]).strip()
            if row.get("note"):
                existing["note"] = str(row["note"]).strip()
            if row.get("takeaway") is not None and str(row.get("takeaway")).strip():
                existing["takeaway"] = str(row["takeaway"]).strip()
            existing["status"] = status
            existing["updated_at"] = ts
            if status == "done":
                existing["completed_at"] = ts
            elif status == "queued" and not existing["queued_at"]:
                existing["queued_at"] = ts

    active = sorted(
        [e for e in items.values() if e["status"] == "queued"],
        key=lambda x: x["queued_at"],
        reverse=True,
    )
    completed = sorted(
        [e for e in items.values() if e["status"] == "done"],
        key=lambda x: x["completed_at"] or x["updated_at"],
        reverse=True,
    )
    return {"active": active, "completed": completed}


def update_learning_queue_md(
    queue_path: Path = QUEUE_PATH, md_path: Path = LEARNING_QUEUE_MD_PATH
) -> None:
    reduced = reduce_reading_queue(queue_path)
    active = reduced["active"]
    completed = reduced["completed"]

    lines = [
        "# Evening Learning Session",
        "",
        "> Auto-updated from `reading_queue.jsonl`. Promote `+` digest picks or clip external links to build tonight's reading list.",
        "",
        f"## Tonight's Queue ({len(active)})",
        "",
    ]
    if active:
        for idx, item in enumerate(active, start=1):
            origin_tag = f"Digest {item['digest_date']}" if item["origin"] == "digest" and item["digest_date"] else "Manual Clip"
            note_part = item["note"] or item["why_it_passed"]
            lines.append(f"{idx}. [{item['title']}]({item['url']}) — **{item['author']}** ({item['source']}) · `{item['category']}` · _{origin_tag}_ (`{item['id']}`)")
            if note_part:
                lines.append(f"   - {note_part}")
    else:
        lines.append("_Queue is empty. Promote `+` items from a daily digest or clip an external link._")

    lines.extend(["", f"## Completed ({len(completed)})", ""])
    if completed:
        for item in completed[:30]:
            done_day = (item["completed_at"] or item["updated_at"])[:10]
            takeaway = f" — Takeaway: {item['takeaway']}" if item["takeaway"] else ""
            lines.append(f"- [{done_day}] [{item['title']}]({item['url']}) ({item['author']}){takeaway}")
    else:
        lines.append("_None completed yet._")

    lines.append("")
    md_path.write_text("\n".join(lines), encoding="utf-8")


def queue_add_item(
    *,
    title: str,
    url: str,
    author: str,
    source: str,
    category: str = "AI & Agents",
    origin: str = "digest",
    digest_date: str = "",
    note: str = "",
    why_it_passed: str = "",
    queue_path: Path = QUEUE_PATH,
    md_path: Path = LEARNING_QUEUE_MD_PATH,
    refresh_ui: bool = True,
) -> dict[str, Any]:
    now_iso = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    item_id = make_item_id(url)
    record = {
        "id": item_id,
        "timestamp": now_iso,
        "status": "queued",
        "title": title.strip(),
        "url": url.strip(),
        "normalized_url": normalize_url(url),
        "author": author.strip(),
        "source": source.strip(),
        "category": category.strip() or "AI & Agents",
        "origin": origin,
        "digest_date": digest_date,
        "note": " ".join(note.split()),
        "why_it_passed": " ".join(why_it_passed.split()),
        "takeaway": "",
    }
    append_jsonl(queue_path, [record])
    update_learning_queue_md(queue_path, md_path)
    if refresh_ui and DOCS_DIR.exists():
        write_ui_data()
    return record


def queue_promote_digest(
    digest_date: str | None = None,
    ranks: list[int] | None = None,
    *,
    queue_path: Path = QUEUE_PATH,
    md_path: Path = LEARNING_QUEUE_MD_PATH,
    feedback_path: Path = FEEDBACK_PATH,
) -> list[dict[str, Any]]:
    digest_path = find_digest_path(digest_date)
    resolved_date = digest_path.stem
    items = parse_digest_markdown(digest_path)
    by_rank = {item.rank: item for item in items}

    latest_fb: dict[int, dict[str, Any]] = {}
    for row in read_jsonl(feedback_path):
        if str(row.get("digest_date") or "") == resolved_date and isinstance(row.get("rank"), int):
            latest_fb[row["rank"]] = row

    if ranks is None:
        target_ranks = [r for r, fb in sorted(latest_fb.items()) if fb.get("rating") == "+"]
    else:
        target_ranks = ranks

    existing_active_ids = {i["id"] for i in reduce_reading_queue(queue_path)["active"]}
    added: list[dict[str, Any]] = []
    for rank in target_ranks:
        item = by_rank.get(rank)
        if item is None:
            continue
        item_id = make_item_id(item.url)
        if item_id in existing_active_ids:
            continue
        note = str((latest_fb.get(rank) or {}).get("note") or "")
        rec = queue_add_item(
            title=item.title,
            url=item.url,
            author=item.author,
            source=item.source,
            category=item.category,
            origin="digest",
            digest_date=resolved_date,
            note=note,
            why_it_passed=item.why_it_passed,
            queue_path=queue_path,
            md_path=md_path,
            refresh_ui=False,
        )
        added.append(rec)
        existing_active_ids.add(item_id)

    if added and DOCS_DIR.exists():
        write_ui_data()
    return added


def queue_update_status(
    item_id: str,
    status: str,
    takeaway: str = "",
    *,
    queue_path: Path = QUEUE_PATH,
    md_path: Path = LEARNING_QUEUE_MD_PATH,
    feedback_path: Path = FEEDBACK_PATH,
    people_path: Path = PEOPLE_PATH,
    refresh_ui: bool = True,
) -> dict[str, Any]:
    if status not in ("queued", "done", "removed"):
        raise ValueError(f"Invalid queue status '{status}'.")
    reduced = reduce_reading_queue(queue_path)
    all_items = {i["id"]: i for i in reduced["active"] + reduced["completed"]}
    target = all_items.get(item_id)
    if target is None:
        raise KeyError(f"Queue item '{item_id}' not found.")

    now_iso = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    clean_takeaway = " ".join(takeaway.split())
    event = {
        "id": item_id,
        "timestamp": now_iso,
        "status": status,
        "title": target["title"],
        "url": target["url"],
        "normalized_url": target["normalized_url"],
        "author": target["author"],
        "source": target["source"],
        "category": target["category"],
        "origin": target["origin"],
        "digest_date": target["digest_date"],
        "note": target["note"],
        "why_it_passed": target["why_it_passed"],
        "takeaway": clean_takeaway or target["takeaway"],
    }
    append_jsonl(queue_path, [event])
    update_learning_queue_md(queue_path, md_path)

    # When finishing an evening learning item with a takeaway, record it as strong positive taste signal.
    if status == "done" and clean_takeaway:
        append_jsonl(
            feedback_path,
            [
                {
                    "timestamp": now_iso,
                    "digest_date": target["digest_date"] or datetime.now(tz=DEFAULT_TZ).strftime("%Y-%m-%d"),
                    "rank": None,
                    "rating": "+",
                    "origin": "evening_takeaway",
                    "note": clean_takeaway,
                    "title": target["title"],
                    "author": target["author"],
                    "source": target["source"],
                    "url": target["url"],
                    "category": target["category"],
                    "score": 10,
                }
            ],
        )
        update_people_md(feedback_path, people_path)

    if refresh_ui and DOCS_DIR.exists():
        write_ui_data()
    return event


def clip_external_link(
    *,
    url: str,
    title: str = "",
    author: str = "",
    source: str = "",
    category: str = "AI & Agents",
    note: str = "",
    add_to_queue: bool = True,
    fetch_meta: bool = True,
    refresh_ui: bool = True,
    feedback_path: Path = FEEDBACK_PATH,
    seen_path: Path = SEEN_PATH,
    people_path: Path = PEOPLE_PATH,
    queue_path: Path = QUEUE_PATH,
    md_path: Path = LEARNING_QUEUE_MD_PATH,
) -> dict[str, Any]:
    url = url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid URL '{url}'. Must start with http:// or https://.")

    host = parsed.netloc.removeprefix("www.")
    meta = fetch_url_metadata(url) if (fetch_meta and (not title or not author or not source)) else {}
    resolved_title = title.strip() or meta.get("title") or host
    resolved_author = _clean_author_name(author.strip()) or meta.get("author") or host
    resolved_source = source.strip() or meta.get("source") or host
    resolved_category = category.strip() or "AI & Agents"
    clean_note = " ".join(note.split())
    now_iso = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    today_str = datetime.now(tz=DEFAULT_TZ).strftime("%Y-%m-%d")

    feedback_record = {
        "timestamp": now_iso,
        "digest_date": today_str,
        "rank": None,
        "rating": "+",
        "origin": "manual_clip",
        "note": clean_note,
        "title": resolved_title,
        "author": resolved_author,
        "source": resolved_source,
        "url": url,
        "category": resolved_category,
        "score": 10,
    }
    append_jsonl(feedback_path, [feedback_record])

    # Mark URL as seen so future digests won't re-surface a link the user already found.
    append_jsonl(
        seen_path,
        [
            {
                "date": today_str,
                "recorded_at": now_iso,
                "rank": 0,
                "origin": "manual_clip",
                "title": resolved_title,
                "author": resolved_author,
                "source": resolved_source,
                "url": url,
                "normalized_url": normalize_url(url),
                "score": 10,
                "category": resolved_category,
                "is_wildcard": resolved_category.lower() == "wild card",
            }
        ],
    )

    update_people_md(feedback_path, people_path)

    queue_item = None
    if add_to_queue:
        queue_item = queue_add_item(
            title=resolved_title,
            url=url,
            author=resolved_author,
            source=resolved_source,
            category=resolved_category,
            origin="manual_clip",
            digest_date=today_str,
            note=clean_note,
            queue_path=queue_path,
            md_path=md_path,
            refresh_ui=False,
        )

    if refresh_ui and DOCS_DIR.exists():
        write_ui_data()

    return {"feedback": feedback_record, "queue_item": queue_item}


def build_taste_memory(
    feedback_path: Path = FEEDBACK_PATH,
    queue_path: Path = QUEUE_PATH,
    max_per_bucket: int = 12,
) -> dict[str, list[dict[str, str]]]:
    """Build compact learned-taste exemplars from clips, ratings, and completed evening takeaways."""
    rows = read_jsonl(feedback_path)
    manual_clips: list[dict[str, str]] = []
    liked: list[dict[str, str]] = []
    disliked: list[dict[str, str]] = []

    for row in reversed(rows):
        origin = str(row.get("origin") or "digest")
        rating = str(row.get("rating") or "").strip().lower()
        item = {
            "title": str(row.get("title") or ""),
            "author": str(row.get("author") or ""),
            "source": str(row.get("source") or ""),
            "category": str(row.get("category") or ""),
            "note": str(row.get("note") or ""),
        }
        if origin == "manual_clip" and len(manual_clips) < max_per_bucket:
            manual_clips.append(item)
        elif rating == "+" and origin != "evening_takeaway" and len(liked) < max_per_bucket:
            liked.append(item)
        elif rating == "-" and len(disliked) < max_per_bucket:
            disliked.append(item)

    completed = reduce_reading_queue(queue_path)["completed"]
    takeaways = [
        {
            "title": c["title"],
            "author": c["author"],
            "source": c["source"],
            "takeaway": c["takeaway"],
        }
        for c in completed
        if c.get("takeaway")
    ][:max_per_bucket]

    return {
        "manual_clips_high_signal": manual_clips,
        "liked_digest_items": liked,
        "disliked_items_avoid": disliked,
        "evening_learning_takeaways": takeaways,
    }


def compute_source_health(
    feedback_path: Path = FEEDBACK_PATH,
    *,
    min_rated: int = PRUNE_MIN_RATED,
    max_signal_rate: float = PRUNE_MAX_SIGNAL_RATE,
) -> dict[str, dict[str, Any]]:
    """Compute per-source feedback health from digest ratings in feedback.jsonl."""
    # Deduplicate by (digest_date, rank) keeping the latest rating per shown digest item.
    latest_by_item: dict[tuple[str, int], dict[str, Any]] = {}
    for row in read_jsonl(feedback_path):
        origin = str(row.get("origin") or "digest")
        if origin != "digest":
            continue
        d_date = str(row.get("digest_date") or "")
        rank = row.get("rank")
        rating = str(row.get("rating") or "").strip().lower()
        if d_date and isinstance(rank, int) and rating in ("+", "-", "skip"):
            latest_by_item[(d_date, rank)] = row

    ordered = sorted(
        latest_by_item.values(),
        key=lambda r: (str(r.get("digest_date") or ""), str(r.get("timestamp") or "")),
    )
    by_source: dict[str, dict[str, Any]] = {}
    for row in ordered:
        src = str(row.get("source") or "").strip()
        if not src:
            continue
        entry = by_source.setdefault(
            src,
            {"up": 0, "down": 0, "skip": 0, "total": 0, "recent": []},
        )
        rating = str(row.get("rating") or "skip").strip().lower()
        if rating == "+":
            entry["up"] += 1
        elif rating == "-":
            entry["down"] += 1
        else:
            entry["skip"] += 1
        entry["total"] += 1
        entry["recent"].append(rating)

    health: dict[str, dict[str, Any]] = {}
    for src, e in by_source.items():
        total = e["total"]
        up = e["up"]
        down = e["down"]
        skip = e["skip"]
        signal_rate = round(up / total, 3) if total else 0.0
        last_five = e["recent"][-min_rated:]
        should_prune = (
            total >= min_rated
            and signal_rate <= max_signal_rate
            and "+" not in last_five
        )
        if should_prune:
            status = "prune"
        elif total >= 3 and up == 0:
            status = "watch"
        elif total >= 1:
            status = "healthy"
        else:
            status = "new"
        health[src] = {
            "up": up,
            "down": down,
            "skip": skip,
            "total": total,
            "signal_rate": signal_rate,
            "status": status,
            "should_prune": should_prune,
        }
    return health


def prune_low_signal_sources(
    feeds_path: Path = FEEDS_PATH,
    feedback_path: Path = FEEDBACK_PATH,
    *,
    dry_run: bool = False,
    min_rated: int = PRUNE_MIN_RATED,
    max_signal_rate: float = PRUNE_MAX_SIGNAL_RATE,
) -> list[dict[str, Any]]:
    """Move sources consistently rated '-' or 'skip' from `sources` to `pruned_sources` in feeds.yaml."""
    if not feeds_path.exists():
        return []
    data = yaml.safe_load(feeds_path.read_text(encoding="utf-8")) or {}
    sources = list(data.get("sources") or [])
    pruned_list = list(data.get("pruned_sources") or [])
    health = compute_source_health(
        feedback_path, min_rated=min_rated, max_signal_rate=max_signal_rate
    )

    kept: list[dict[str, Any]] = []
    newly_pruned: list[dict[str, Any]] = []
    now_iso = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    for src in sources:
        name = str(src.get("name") or "")
        h = health.get(name)
        if h and h["should_prune"]:
            archived = dict(src)
            archived["pruned_at"] = now_iso
            archived["pruned_reason"] = (
                f"Auto-pruned: {h['up']}+ / {h['down']}- / {h['skip']} skip "
                f"({int(h['signal_rate'] * 100)}% signal across {h['total']} rated items)"
            )
            newly_pruned.append(archived)
            pruned_list.append(archived)
        else:
            kept.append(src)

    if newly_pruned and not dry_run:
        data["sources"] = kept
        data["pruned_sources"] = pruned_list
        header = (
            "# Seeded long-form & aggregator sources for news-radar.\n"
            f"# Sources with >= {min_rated} rated items, <= {int(max_signal_rate * 100)}% '+' signal, "
            "and 0 recent '+' are auto-moved to `pruned_sources`.\n\n"
        )
        feeds_path.write_text(
            header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
    return newly_pruned


def cmd_prune(args: argparse.Namespace) -> int:
    pruned = prune_low_signal_sources(dry_run=bool(args.dry_run))
    if not pruned:
        print(
            f"No sources met auto-prune criteria "
            f"(>= {PRUNE_MIN_RATED} rated items, <= {int(PRUNE_MAX_SIGNAL_RATE * 100)}% '+' signal, 0 recent '+')."
        )
        return 0
    verb = "Would prune" if args.dry_run else "Auto-pruned"
    for src in pruned:
        print(f"- {verb}: {src['name']} ({src['pruned_reason']})")
    if not args.dry_run and DOCS_DIR.exists():
        write_ui_data()
    return 0


def log_ratings(
    digest_date: str | None,
    ratings_to_log: list[tuple[int, str, str]],
    *,
    promote_liked: bool = False,
    auto_prune: bool = True,
) -> list[dict[str, Any]]:
    digest_path = find_digest_path(digest_date)
    resolved_date = digest_path.stem
    items = parse_digest_markdown(digest_path)
    if not items:
        raise ValueError(f"No numbered items found in {digest_path}")
    by_rank = {item.rank: item for item in items}

    now_iso = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    records: list[dict[str, Any]] = []
    liked_ranks: list[int] = []
    for rank, rating, note in ratings_to_log:
        rating_norm = rating.strip().lower()
        if rating_norm not in ("+", "-", "skip"):
            raise ValueError(f"Invalid rating '{rating}' for rank {rank}; expected '+', '-', or 'skip'.")
        item = by_rank.get(rank)
        if item is None:
            print(f"[warn] rank {rank} not found in {digest_path.name}; skipping.", file=sys.stderr)
            continue
        if rating_norm == "+":
            liked_ranks.append(item.rank)
        records.append(
            {
                "timestamp": now_iso,
                "digest_date": resolved_date,
                "rank": item.rank,
                "rating": rating_norm,
                "origin": "digest",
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
    if promote_liked and liked_ranks:
        queue_promote_digest(resolved_date, ranks=liked_ranks)
    if auto_prune:
        pruned = prune_low_signal_sources(FEEDS_PATH, FEEDBACK_PATH)
        for src in pruned:
            print(f"[auto-prune] Removed low-signal source '{src['name']}': {src['pruned_reason']}", file=sys.stderr)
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

    records = log_ratings(digest_date, ratings_to_log, promote_liked=bool(getattr(args, "queue_liked", False)))
    if not records:
        print("No valid ratings recorded.", file=sys.stderr)
        return 1

    extra = " and promoted `+` items to Evening Learning Session" if getattr(args, "queue_liked", False) else ""
    print(f"Logged {len(records)} rating(s) to feedback.jsonl, updated people.md{extra}.")
    return 0


def cmd_clip(args: argparse.Namespace) -> int:
    res = clip_external_link(
        url=args.url,
        title=args.title or "",
        author=args.author or "",
        source=args.source or "",
        category=args.category or "AI & Agents",
        note=args.note or "",
        add_to_queue=not args.no_queue,
    )
    fb = res["feedback"]
    q_msg = " + queued for Evening Learning Session" if res["queue_item"] else ""
    print(f"Clipped '{fb['title']}' ({fb['author']} — {fb['source']}) into taste memory{q_msg}.")
    return 0


def cmd_queue(args: argparse.Namespace) -> int:
    action = args.queue_action
    if action == "list":
        reduced = reduce_reading_queue(QUEUE_PATH)
        active = reduced["active"]
        if not active:
            print("Evening Learning queue is empty.")
            return 0
        print(f"Evening Learning Session ({len(active)} queued):\n")
        for idx, item in enumerate(active, start=1):
            print(f"{idx}. [{item['id']}] {item['title']} — {item['author']} ({item['source']})")
            print(f"   {item['url']}")
            if item["note"] or item["why_it_passed"]:
                print(f"   Note: {item['note'] or item['why_it_passed']}")
        return 0

    if action == "promote":
        ranks = [int(x.strip()) for x in args.ranks.split(",") if x.strip()] if args.ranks else None
        added = queue_promote_digest(args.date, ranks=ranks)
        print(f"Promoted {len(added)} item(s) to Evening Learning Session (reading_queue.jsonl & learning_queue.md).")
        return 0

    if action == "done":
        ev = queue_update_status(args.item_id, "done", takeaway=args.takeaway or "")
        print(f"Marked '{ev['title']}' as learned.")
        return 0

    if action == "remove":
        ev = queue_update_status(args.item_id, "removed")
        print(f"Removed '{ev['title']}' from Evening Learning Session.")
        return 0

    return 1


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
        "You calibrate a personal discovery radar rubric (taste.md) from the last 7 days of feedback "
        "(including manual_clip external links and evening_takeaway learning notes).\n"
        "Rules:\n"
        "- Propose only minimal, surgical updates to taste.md backed by explicit user feedback.\n"
        "- Preserve the overall structure and Output Contract of taste.md.\n"
        "- Highlight domains/blogs from manual_clip entries as concrete new RSS/Atom feed candidates for feeds.yaml.\n"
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
    clip_domains: dict[str, int] = defaultdict(int)
    source_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"+": 0, "-": 0, "skip": 0})
    for r in recent:
        rating = r.get("rating", "skip")
        source = r.get("source", "Unknown")
        if rating in ("+", "-", "skip"):
            source_stats[source][rating] += 1
        if rating == "+" and r.get("author"):
            author_up[str(r["author"])] += 1
        if r.get("origin") == "manual_clip" and r.get("url"):
            host = urlparse(str(r["url"])).netloc.removeprefix("www.")
            if host:
                clip_domains[host] += 1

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
    ] or ["Keep rating digests or clipping links to surface authors with 2+ upvotes."]

    feed_suggestions: list[str] = []
    for host, count in sorted(clip_domains.items(), key=lambda x: -x[1]):
        feed_suggestions.append(
            f"Consider adding an RSS/Atom feed for `{host}` ({count} manually clipped link(s))."
        )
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
    """Compile digests, feedback, clips, evening queue, people, taste, and sources into docs/data.json."""
    feedback_rows = read_jsonl(FEEDBACK_PATH)
    latest_feedback: dict[tuple[str, int], dict[str, Any]] = {}
    author_stats: dict[str, dict[str, Any]] = {}
    manual_clips: list[dict[str, Any]] = []

    for row in feedback_rows:
        d_date = str(row.get("digest_date") or "")
        rank = row.get("rank")
        rating = str(row.get("rating") or "").strip().lower()
        origin = str(row.get("origin") or "digest")
        if d_date and isinstance(rank, int) and rating in ("+", "-", "skip"):
            latest_feedback[(d_date, rank)] = {
                "rating": rating,
                "note": str(row.get("note") or ""),
                "timestamp": str(row.get("timestamp") or ""),
            }

        if origin == "manual_clip" and row.get("url"):
            manual_clips.append(
                {
                    "id": make_item_id(str(row["url"])),
                    "timestamp": str(row.get("timestamp") or ""),
                    "date": d_date,
                    "title": str(row.get("title") or ""),
                    "url": str(row.get("url") or ""),
                    "author": str(row.get("author") or ""),
                    "source": str(row.get("source") or ""),
                    "category": str(row.get("category") or "AI & Agents"),
                    "note": str(row.get("note") or ""),
                }
            )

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

    queue_state = reduce_reading_queue(QUEUE_PATH)
    active_queue_ids = {q["id"] for q in queue_state["active"]}
    done_queue_ids = {q["id"] for q in queue_state["completed"]}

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
                item_id = make_item_id(item.url)
                q_status = (
                    "queued"
                    if item_id in active_queue_ids
                    else "done"
                    if item_id in done_queue_ids
                    else None
                )
                serialized_items.append(
                    {
                        "id": item_id,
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
                        "queue_status": q_status,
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

    feeds_doc = yaml.safe_load(FEEDS_PATH.read_text(encoding="utf-8")) if FEEDS_PATH.exists() else {}
    raw_sources = list((feeds_doc or {}).get("sources") or [])
    pruned_sources = list((feeds_doc or {}).get("pruned_sources") or [])
    source_health = compute_source_health(FEEDBACK_PATH)
    sources = [
        {
            **src,
            "health": source_health.get(
                str(src.get("name") or ""),
                {"up": 0, "down": 0, "skip": 0, "total": 0, "signal_rate": 0.0, "status": "new", "should_prune": False},
            ),
        }
        for src in raw_sources
    ]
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
            "manual_clips": len(manual_clips),
            "queue_active": len(queue_state["active"]),
            "queue_completed": len(queue_state["completed"]),
            "pruned_sources": len(pruned_sources),
        },
        "digests": digests,
        "queue": queue_state,
        "clips": list(reversed(manual_clips)),
        "people": {
            "recurring": recurring,
            "watchlist": watchlist,
        },
        "sources": sources,
        "pruned_sources": pruned_sources,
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
        f"({payload['stats']['total_digests']} digest(s), {payload['stats']['total_rated']} rated, "
        f"{payload['stats']['queue_active']} queued for evening)."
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

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        return json.loads(raw or "{}")

    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] == "/api/data":
            self._send_json(200, build_ui_data())
            return
        super().do_GET()

    def do_POST(self) -> None:
        route = self.path.split("?", 1)[0]
        try:
            body = self._read_json_body()
            if route == "/api/rate":
                digest_date = str(body.get("date") or "").strip() or None
                entries = body.get("ratings") or []
                promote_liked = bool(body.get("promote_liked", False))
                if not isinstance(entries, list) or not entries:
                    self._send_json(400, {"error": "Provide a non-empty 'ratings' list."})
                    return
                parsed: list[tuple[int, str, str]] = [
                    (int(e["rank"]), str(e["rating"]), str(e.get("note") or ""))
                    for e in entries
                ]
                saved = log_ratings(digest_date, parsed, promote_liked=promote_liked)
                self._send_json(200, {"ok": True, "saved": len(saved), "data": build_ui_data()})
                return

            if route == "/api/clip":
                url = str(body.get("url") or "").strip()
                res = clip_external_link(
                    url=url,
                    title=str(body.get("title") or ""),
                    author=str(body.get("author") or ""),
                    source=str(body.get("source") or ""),
                    category=str(body.get("category") or "AI & Agents"),
                    note=str(body.get("note") or ""),
                    add_to_queue=bool(body.get("add_to_queue", True)),
                )
                self._send_json(200, {"ok": True, "clipped": res["feedback"], "data": build_ui_data()})
                return

            if route == "/api/queue":
                action = str(body.get("action") or "").strip().lower()
                if action == "promote":
                    digest_date = str(body.get("date") or "").strip() or None
                    ranks_raw = body.get("ranks")
                    ranks = [int(r) for r in ranks_raw] if isinstance(ranks_raw, list) else None
                    added = queue_promote_digest(digest_date, ranks=ranks)
                    self._send_json(200, {"ok": True, "added": len(added), "data": build_ui_data()})
                    return
                if action in ("done", "remove", "queued"):
                    item_id = str(body.get("id") or "").strip()
                    status = "removed" if action == "remove" else action
                    takeaway = str(body.get("takeaway") or "")
                    ev = queue_update_status(item_id, status, takeaway=takeaway)
                    self._send_json(200, {"ok": True, "item": ev, "data": build_ui_data()})
                    return
                self._send_json(400, {"error": f"Unknown queue action '{action}'."})
                return

            self._send_json(404, {"error": "Not found"})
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
        default=120,
        help="Max unseen candidates passed to the single rerank call (default: 120).",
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
    p_rate.add_argument(
        "--queue-liked",
        action="store_true",
        help="Also move all `+` rated items into the Evening Learning Session queue.",
    )
    p_rate.set_defaults(func=cmd_rate)

    p_prune = sub.add_parser("prune", help="Auto-prune consistently noisy/skipped sources from feeds.yaml.")
    p_prune.add_argument("--dry-run", action="store_true", help="Show sources that would be pruned without editing feeds.yaml.")
    p_prune.set_defaults(func=cmd_prune)

    p_clip = sub.add_parser("clip", help="Save an external useful link into taste memory and evening queue.")
    p_clip.add_argument("--url", type=str, required=True, help="URL found outside seeded feeds.")
    p_clip.add_argument("--title", type=str, default="", help="Optional title (auto-fetched if omitted).")
    p_clip.add_argument("--author", type=str, default="", help="Optional author/creator name.")
    p_clip.add_argument("--source", type=str, default="", help="Optional publication/site name.")
    p_clip.add_argument("--category", type=str, default="AI & Agents", help="Category label.")
    p_clip.add_argument("--note", type=str, default="", help="1-line note on why this link is useful.")
    p_clip.add_argument("--no-queue", action="store_true", help="Log as taste signal without adding to evening queue.")
    p_clip.set_defaults(func=cmd_clip)

    p_queue = sub.add_parser("queue", help="Manage your Evening Learning Session reading queue.")
    q_sub = p_queue.add_subparsers(dest="queue_action", required=True)

    q_list = q_sub.add_parser("list", help="List items queued for tonight's learning session.")
    q_list.set_defaults(func=cmd_queue)

    q_prom = q_sub.add_parser("promote", help="Move `+` digest picks into the evening learning queue.")
    q_prom.add_argument("--date", type=str, default=None, help="Digest date (default: latest).")
    q_prom.add_argument("--ranks", type=str, default=None, help="Comma-separated ranks (default: all `+` items).")
    q_prom.set_defaults(func=cmd_queue)

    q_done = q_sub.add_parser("done", help="Mark a queued item as learned with an optional takeaway.")
    q_done.add_argument("item_id", type=str, help="Queue item ID.")
    q_done.add_argument("--takeaway", type=str, default="", help="Key takeaway (also trains taste memory).")
    q_done.set_defaults(func=cmd_queue)

    q_rm = q_sub.add_parser("remove", help="Remove an item from the evening learning queue.")
    q_rm.add_argument("item_id", type=str, help="Queue item ID.")
    q_rm.set_defaults(func=cmd_queue)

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

    p_ui = sub.add_parser("build-ui", help="Compile digests, feedback, queue, and people into docs/data.json.")
    p_ui.set_defaults(func=cmd_build_ui)

    p_serve = sub.add_parser("serve", help="Serve the news-radar web UI locally with live saves.")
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
