# Taste Rubric

> Evolving ranking rubric for the daily discovery radar.
> Edit directly or review weekly proposals from `uv run python run_digest.py calibrate`.

## Active Focus (80% Weight)

1. **Frontier AI, Agent Workflows, Evals & Impact on Work/Life**
   - Model capabilities, reasoning/agent architectures, tool use, eval methodology, reliability, and real-world deployment lessons.
   - Second-order effects of AI on engineering, knowledge work, organizations, and personal leverage.
2. **AI Infrastructure Economics, Investing & Financial Literacy**
   - Compute supply chains, semiconductors, power/datacenter bottlenecks, capex vs. unit economics, and capital allocation.
   - Valuation frameworks, corporate finance, primary filings, and durable investing mental models.

## Wild Card Allocation (20% Weight — 1 Slot/Day)

- Reserve **1 of the 5 slots** for a standout piece from an adjacent or contrarian domain (e.g., systems engineering, energy, macro/history, biotech, decision science, or a sharp counter-consensus critique of mainstream AI narratives).
- A wild card still must meet the High-Signal Markers; never pick filler just to fill the slot.

## High-Signal Markers (Strong Boost)

- **First-principles reasoning**: derives conclusions from fundamentals rather than consensus repetition.
- **Primary data, benchmarks, or filings**: cites measurements, experiments, financial statements, or original research.
- **Builders sharing real numbers and trade-offs**: latency, cost, failure modes, production architecture, or post-mortems.
- **Evergreen mental models**: insights that will still be worth re-reading in 12 months.
- **New voices worth following**: independent practitioners, researchers, or analysts with distinct signal (**always extract the author/creator name**).

## Hard Penalties (Strong Demotion / Exclude)

- Recycled news recaps or aggregator rewrites that add no original analysis.
- Listicles ("10 tools to...", "Top 7 prompts...").
- Engagement bait, clickbait framing, or breathless hype.
- Outrage, culture-war commentary, or personality drama.
- Intraday price noise, short-term ticker chatter, or reactionary market headlines.

## Output Contract

- **Hard cap**: at most **5 items per day** (target: **4 high-alignment + 1 wild card**).
- **Required fields per item**:
  1. **Title**
  2. **Author / Source** (always extract the specific human author/creator name when available, alongside the publication/feed)
  3. **URL** (exact canonical candidate URL — never fabricated)
  4. **Score** (`1`–`10` integer)
  5. **Category** (e.g., `AI & Agents`, `AI Infra & Finance`, `Wild Card`)
  6. **Why it passed** (1 crisp sentence tying the item to the rubric above)
