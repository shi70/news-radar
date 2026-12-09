from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

import run_digest as rd


def test_normalize_url_strips_tracking_and_trailing_slash() -> None:
    url = "https://WWW.Example.com/post/abc/?utm_source=hn&b=2&a=1&fbclid=xyz#section"
    assert rd.normalize_url(url) == "https://example.com/post/abc?a=1&b=2"


def test_parse_ratings_arg_handles_commas_in_notes() -> None:
    parsed = rd.parse_ratings_arg("1:+ great math, real capex numbers,3:- pure fluff,2:skip")
    assert parsed == [
        (1, "+", "great math, real capex numbers"),
        (3, "-", "pure fluff"),
        (2, "skip", ""),
    ]


def test_digest_markdown_roundtrip(tmp_path: Path) -> None:
    items = [
        rd.DigestItem(
            rank=1,
            title="Agent Evals in Production",
            author="Simon Willison",
            source="Simon Willison",
            url="https://simonwillison.net/2026/dec/agent-evals/",
            score=9,
            category="AI & Agents",
            is_wildcard=False,
            why_it_passed="Concrete benchmark numbers and failure modes from real deployments.",
        ),
        rd.DigestItem(
            rank=2,
            title="Grid Transformers and Lead Times",
            author="Jane Doe",
            source="Hacker News",
            url="https://example.org/grid-transformers",
            score=8,
            category="Wild Card",
            is_wildcard=True,
            why_it_passed="First-principles supply-chain bottleneck analysis adjacent to AI power.",
        ),
    ]
    md = rd.format_digest_markdown(
        items,
        digest_date="2026-12-08",
        hours=72,
        total_fetched=20,
        fresh_candidates=15,
        model_label="gemini-4-neon (MEDIUM)",
    )
    digest_file = tmp_path / "2026-12-08.md"
    digest_file.write_text(md, encoding="utf-8")

    parsed = rd.parse_digest_markdown(digest_file)
    assert len(parsed) == 2
    assert parsed[0].author == "Simon Willison"
    assert parsed[0].score == 9
    assert parsed[0].is_wildcard is False
    assert parsed[1].is_wildcard is True
    assert parsed[1].url == "https://example.org/grid-transformers"


def test_update_people_md_promotes_recurring_and_keeps_manual_notes(tmp_path: Path) -> None:
    feedback = tmp_path / "feedback.jsonl"
    people = tmp_path / "people.md"
    people.write_text(
        "# Old\n> Add manual notes below the `<!-- manual-notes -->` marker.\n\n"
        "<!-- manual-notes -->\n## Manual Notes\n\n- Keep watching Dylan Patel\n",
        encoding="utf-8",
    )
    rd.append_jsonl(
        feedback,
        [
            {
                "timestamp": "2026-12-07T12:00:00Z",
                "digest_date": "2026-12-07",
                "rating": "+",
                "author": "Nathan Lambert",
                "source": "Interconnects",
                "note": "sharp RLHF breakdown",
            },
            {
                "timestamp": "2026-12-08T12:00:00Z",
                "digest_date": "2026-12-08",
                "rating": "+",
                "author": "Nathan Lambert",
                "source": "Interconnects",
                "note": "primary eval numbers",
            },
            {
                "timestamp": "2026-12-08T12:05:00Z",
                "digest_date": "2026-12-08",
                "rating": "+",
                "author": "Aswath Damodaran",
                "source": "Musings on Markets",
                "note": "clean DCF framework",
            },
        ],
    )
    rd.update_people_md(feedback_path=feedback, people_path=people)
    text = people.read_text(encoding="utf-8")
    assert "| Nathan Lambert | Interconnects | 2 | 0 | 2026-12-08 |" in text
    assert "| Aswath Damodaran | Musings on Markets | 2026-12-08 | clean DCF framework |" in text
    assert "- Keep watching Dylan Patel" in text
    assert text.count("## Recurring Voices") == 1


def test_dedupe_keeps_curated_ahead_of_hn_cap() -> None:
    now = datetime.now(tz=timezone.utc)
    curated = rd.Candidate(
        title="Deep Dive",
        url="https://semianalysis.com/p/deep-dive",
        normalized_url="https://semianalysis.com/p/deep-dive",
        author="Dylan Patel",
        source="SemiAnalysis",
        published_at=now,
        summary="Real fab numbers.",
    )
    hn_items = [
        rd.Candidate(
            title=f"HN Story {i}",
            url=f"https://example.com/{i}",
            normalized_url=f"https://example.com/{i}",
            author="pg",
            source="Hacker News",
            published_at=now,
            summary="HN item",
            hn_score=500 - i,
        )
        for i in range(5)
    ]
    seen = {rd.normalize_url("https://example.com/0")}
    result = rd.dedupe_and_cap_candidates(hn_items + [curated], seen_urls=seen, max_candidates=3)
    assert len(result) == 3
    assert result[0].source == "SemiAnalysis"
    assert all(c.url != "https://example.com/0" for c in result)


def test_rerank_mock_enforces_ten_item_cap() -> None:
    now = datetime.now(tz=timezone.utc)
    cands = [
        rd.Candidate(
            title=f"Agent Benchmark Study {i}",
            url=f"https://example.com/a/{i}",
            normalized_url=f"https://example.com/a/{i}",
            author=f"Author {i}",
            source=f"Source {i}",
            published_at=now,
            summary="Measured eval latency and unit economics.",
        )
        for i in range(14)
    ]
    items = rd.rerank_mock(cands)
    assert len(items) == 10
    assert [i.rank for i in items] == list(range(1, 11))
    assert sum(1 for i in items if i.is_wildcard) == 2


def test_invalid_thinking_level_raises() -> None:
    with pytest.raises(ValueError, match="Invalid thinking level"):
        rd._gemini_generate_json(
            api_key="dummy",
            model="gemini-4-neon",
            thinking_level="MINIMAL",
            system_prompt="s",
            user_prompt="u",
            json_schema={"type": "object"},
        )


def test_clean_author_name_strips_email_suffixes() -> None:
    assert rd._clean_author_name("Aswath Damodaran (noreply@blogger.com)") == "Aswath Damodaran"
    assert rd._clean_author_name("Nathan Lambert <nathan@example.com>") == "Nathan Lambert"


def test_calibrate_heuristic_returns_diffable_proposal() -> None:
    taste = rd.TASTE_PATH.read_text(encoding="utf-8")
    recent = [
        {"rating": "+", "author": "Nathan Lambert", "source": "Interconnects", "note": "great RL math"},
        {"rating": "+", "author": "Nathan Lambert", "source": "Interconnects", "note": "clear eval table"},
        {"rating": "-", "author": "Anon", "source": "Hacker News", "note": "recycled hype"},
    ]
    res = rd._calibrate_heuristic(recent, taste)
    assert "great RL math" in res["proposed_taste_md"]
    assert "recycled hype" in res["proposed_taste_md"]
    assert any("Nathan Lambert" in s for s in res["author_suggestions"])


def test_build_ui_data_includes_digests_and_feedback() -> None:
    payload = rd.build_ui_data()
    assert payload["repo"] == "shi70/news-radar"
    assert len(payload["sources"]) >= 13
    assert payload["stats"]["total_digests"] >= 1
    first = payload["digests"][0]
    assert first["date"] == "2026-12-08"
    assert len(first["items"]) == 5
    assert first["items"][0]["feedback"]["rating"] == "+"


def test_x_handle_query_batching_respects_limit() -> None:
    handles = [f"researcher_{i:02d}" for i in range(40)]
    queries = rd._batch_x_handle_queries(handles, max_query_len=200)
    assert len(queries) >= 2
    assert all(len(q) <= 200 for q in queries)
    assert all(q.endswith(") -is:retweet -is:reply") for q in queries)


def test_parse_x_tweets_expands_note_tweet_and_filters_likes() -> None:
    now = datetime.now(tz=timezone.utc)
    payload = {
        "data": [
            {
                "id": "1900000001",
                "author_id": "u1",
                "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "text": "Short truncated preview https://t.co/abc",
                "note_tweet": {
                    "text": "First-principles breakdown of inference KV-cache bottlenecks and real latency numbers. Read https://t.co/abc",
                    "entities": {
                        "urls": [{"url": "https://t.co/abc", "expanded_url": "https://example.org/kv-cache"}]
                    },
                },
                "public_metrics": {"like_count": 240, "bookmark_count": 90, "retweet_count": 40, "reply_count": 12},
            },
            {
                "id": "1900000002",
                "author_id": "u1",
                "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "text": "Low engagement tweet that should be filtered out by min_likes threshold.",
                "public_metrics": {"like_count": 5, "bookmark_count": 0, "retweet_count": 0, "reply_count": 0},
            },
        ],
        "includes": {
            "users": [{"id": "u1", "name": "Andrej Karpathy", "username": "karpathy"}]
        },
    }
    cfg = {"name": "X — Voices", "min_likes": 50, "min_text_len": 40, "category_hint": "AI & Agents"}
    cutoff = now.replace(hour=0, minute=0, second=0, microsecond=0)
    cands = rd._parse_x_tweets(payload, cfg, cutoff)
    assert len(cands) == 1
    assert cands[0].author == "Andrej Karpathy (@karpathy)"
    assert cands[0].url == "https://x.com/karpathy/status/1900000001"
    assert "https://example.org/kv-cache" in cands[0].summary
    assert "240 likes" in cands[0].summary


def test_clip_external_link_and_evening_queue_lifecycle(tmp_path: Path) -> None:
    fb = tmp_path / "feedback.jsonl"
    seen = tmp_path / "seen.jsonl"
    people = tmp_path / "people.md"
    queue = tmp_path / "reading_queue.jsonl"
    queue_md = tmp_path / "learning_queue.md"

    res = rd.clip_external_link(
        url="https://blog.example.org/agent-scaling-laws?utm_source=x",
        title="Agent Scaling Laws",
        author="Ada Lovelace",
        source="Example Blog",
        category="AI & Agents",
        note="Great empirical power-law curves",
        add_to_queue=True,
        fetch_meta=False,
        refresh_ui=False,
        feedback_path=fb,
        seen_path=seen,
        people_path=people,
        queue_path=queue,
        md_path=queue_md,
    )
    assert res["feedback"]["origin"] == "manual_clip"
    assert res["queue_item"] is not None
    item_id = res["queue_item"]["id"]

    # Should be in active evening queue and taste memory
    reduced = rd.reduce_reading_queue(queue)
    assert len(reduced["active"]) == 1
    assert reduced["active"][0]["id"] == item_id
    assert "Agent Scaling Laws" in queue_md.read_text(encoding="utf-8")

    # Marking done with a takeaway moves it to completed and logs evening_takeaway into taste memory
    rd.queue_update_status(
        item_id,
        "done",
        takeaway="Tool-call verification beats raw parameter scale",
        queue_path=queue,
        md_path=queue_md,
        feedback_path=fb,
        people_path=people,
        refresh_ui=False,
    )
    reduced2 = rd.reduce_reading_queue(queue)
    assert len(reduced2["active"]) == 0
    assert len(reduced2["completed"]) == 1

    memory = rd.build_taste_memory(feedback_path=fb, queue_path=queue)
    assert len(memory["manual_clips_high_signal"]) == 1
    assert memory["manual_clips_high_signal"][0]["title"] == "Agent Scaling Laws"
    assert len(memory["evening_learning_takeaways"]) == 1
    assert "Tool-call verification" in memory["evening_learning_takeaways"][0]["takeaway"]

    # Calibrate heuristic should suggest adding blog.example.org as a feed
    cal = rd._calibrate_heuristic(rd.read_jsonl(fb), rd.TASTE_PATH.read_text(encoding="utf-8"))
    assert any("blog.example.org" in s for s in cal["feed_suggestions"])


def test_prune_low_signal_sources_removes_consistently_noisy_feed(tmp_path: Path) -> None:
    feeds = tmp_path / "feeds.yaml"
    fb = tmp_path / "feedback.jsonl"
    feeds.write_text(
        "sources:\n"
        "  - name: Noisy Source\n"
        "    type: rss\n"
        "    url: https://noisy.example/feed\n"
        "  - name: Good Source\n"
        "    type: rss\n"
        "    url: https://good.example/feed\n"
        "pruned_sources: []\n",
        encoding="utf-8",
    )
    rows = [
        {"timestamp": f"2026-12-0{i}T12:00:00Z", "digest_date": f"2026-12-0{i}", "rank": 1, "rating": "-" if i % 2 else "skip", "origin": "digest", "source": "Noisy Source"}
        for i in range(1, 6)
    ] + [
        {"timestamp": "2026-12-01T12:00:00Z", "digest_date": "2026-12-01", "rank": 2, "rating": "+", "origin": "digest", "source": "Good Source"},
        {"timestamp": "2026-12-02T12:00:00Z", "digest_date": "2026-12-02", "rank": 2, "rating": "-", "origin": "digest", "source": "Good Source"},
    ]
    rd.append_jsonl(fb, rows)

    pruned = rd.prune_low_signal_sources(feeds_path=feeds, feedback_path=fb)
    assert [p["name"] for p in pruned] == ["Noisy Source"]

    import yaml
    doc = yaml.safe_load(feeds.read_text(encoding="utf-8"))
    assert [s["name"] for s in doc["sources"]] == ["Good Source"]
    assert [p["name"] for p in doc["pruned_sources"]] == ["Noisy Source"]
    assert "Auto-pruned" in doc["pruned_sources"][0]["pruned_reason"]




