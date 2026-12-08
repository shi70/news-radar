/* News Radar Web UI Controller */

const QUICK_TAGS = {
  "+": ["first-principles", "primary data", "follow author", "evergreen model"],
  "-": ["too niche", "fluff / recap", "low relevance", "already knew"],
  "skip": ["save for later", "no time"]
};

const appState = {
  data: null,
  localApi: false,
  view: "digest",
  selectedDate: null,
  categoryFilter: "ALL",
  focusedIndex: 0,
  drafts: {}, // { [date]: { [rank]: { rating, note } } }
  toast: { text: "", error: false }
};

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function getHost(url) {
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url;
  }
}

function getGhSettings() {
  return {
    repo: localStorage.getItem("news_radar_gh_repo") || appState.data?.repo || "shi70/news-radar",
    token: localStorage.getItem("news_radar_gh_token") || ""
  };
}

function draftKey(date) {
  return `news_radar_draft_${date}`;
}

function loadDraftsForDate(digest) {
  if (!digest) return;
  if (appState.drafts[digest.date]) return;
  let stored = {};
  try {
    stored = JSON.parse(localStorage.getItem(draftKey(digest.date)) || "{}") || {};
  } catch {
    stored = {};
  }
  const map = {};
  for (const item of digest.items) {
    if (stored[item.rank]) {
      map[item.rank] = stored[item.rank];
    } else if (item.feedback) {
      map[item.rank] = { rating: item.feedback.rating, note: item.feedback.note || "" };
    } else {
      map[item.rank] = { rating: null, note: "" };
    }
  }
  appState.drafts[digest.date] = map;
}

function persistDrafts(date) {
  try {
    localStorage.setItem(draftKey(date), JSON.stringify(appState.drafts[date] || {}));
  } catch {}
}

function currentDigest() {
  if (!appState.data?.digests?.length) return null;
  return (
    appState.data.digests.find(d => d.date === appState.selectedDate) ||
    appState.data.digests[0]
  );
}

function buildRatingsPayload(digest) {
  if (!digest) return [];
  const d = appState.drafts[digest.date] || {};
  const list = [];
  for (const item of digest.items) {
    const entry = d[item.rank];
    if (!entry || !entry.rating) continue;
    list.push({
      rank: item.rank,
      rating: entry.rating,
      note: (entry.note || "").trim().replace(/\s+/g, " ")
    });
  }
  return list;
}

function formatRatingsString(list) {
  return list
    .map(r => (r.note ? `${r.rank}:${r.rating} ${r.note}` : `${r.rank}:${r.rating}`))
    .join(", ");
}

function showToast(text, isError = false) {
  appState.toast = { text, error: isError };
  const el = document.getElementById("toast-msg");
  if (el) {
    el.textContent = text;
    el.className = isError ? "toast error" : "toast";
  }
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => {
    appState.toast = { text: "", error: false };
    const t = document.getElementById("toast-msg");
    if (t) t.textContent = "";
  }, 4000);
}

function initTheme() {
  const saved = localStorage.getItem("news_radar_theme");
  const prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  const theme = saved || (prefersDark ? "dark" : "light");
  document.documentElement.setAttribute("data-theme", theme);
  document.getElementById("theme-icon").textContent = theme === "dark" ? "☀" : "☾";
}

function toggleTheme() {
  const cur = document.documentElement.getAttribute("data-theme") || "light";
  const next = cur === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", next);
  localStorage.setItem("news_radar_theme", next);
  document.getElementById("theme-icon").textContent = next === "dark" ? "☀" : "☾";
}

function updateSidebar() {
  const data = appState.data;
  if (!data) return;

  document.getElementById("repo-slug").textContent = data.repo || "shi70/news-radar";
  document.getElementById("count-digests").textContent = String(data.stats?.total_digests ?? 0);
  const peopleCount = (data.people?.recurring?.length || 0) + (data.people?.watchlist?.length || 0);
  document.getElementById("count-people").textContent = String(peopleCount);
  document.getElementById("count-sources").textContent = String(data.sources?.length || 0);

  document.querySelectorAll(".nav-btn").forEach(btn => {
    btn.classList.toggle("active", btn.dataset.view === appState.view);
  });

  const dateList = document.getElementById("date-list");
  dateList.innerHTML = (data.digests || [])
    .map(d => {
      const rated = d.items.filter(i => i.feedback).length;
      const active = d.date === appState.selectedDate && appState.view === "digest";
      return `
        <button type="button" class="date-btn ${active ? "active" : ""}" data-date="${esc(d.date)}">
          <span>${esc(d.date)}</span>
          <span class="nav-count">${rated}/${d.items.length}</span>
        </button>
      `;
    })
    .join("");

  dateList.querySelectorAll(".date-btn").forEach(btn => {
    btn.addEventListener("click", () => {
      appState.view = "digest";
      appState.selectedDate = btn.dataset.date;
      appState.categoryFilter = "ALL";
      appState.focusedIndex = 0;
      render();
    });
  });

  const dot = document.getElementById("mode-dot");
  const modeText = document.getElementById("mode-text");
  const gh = getGhSettings();
  if (appState.localApi) {
    dot.className = "status-dot live";
    modeText.textContent = "Local server · live save";
  } else if (gh.token) {
    dot.className = "status-dot gh";
    modeText.textContent = "Static · GitHub sync ready";
  } else {
    dot.className = "status-dot";
    modeText.textContent = "Static · copy or link GitHub";
  }
}

function renderDigestView() {
  const main = document.getElementById("main-content");
  const digest = currentDigest();
  if (!digest) {
    main.innerHTML = `
      <div class="empty-state">
        No digests found yet. Run <code class="mono">uv run python run_digest.py run</code> to generate your first digest.
      </div>
    `;
    return;
  }

  loadDraftsForDate(digest);
  const drafts = appState.drafts[digest.date] || {};
  const categories = ["ALL", ...new Set(digest.items.map(i => i.category))];
  const visible =
    appState.categoryFilter === "ALL"
      ? digest.items
      : digest.items.filter(i => i.category === appState.categoryFilter);

  const ratedPayload = buildRatingsPayload(digest);
  const ratingString = formatRatingsString(ratedPayload);
  const gh = getGhSettings();

  const filterButtons = categories
    .map(cat => {
      const count = cat === "ALL"
        ? digest.items.length
        : digest.items.filter(i => i.category === cat).length;
      const label = cat === "ALL" ? `All (${count})` : `${cat} (${count})`;
      return `
        <button type="button" class="filter-pill ${appState.categoryFilter === cat ? "active" : ""}" data-cat="${esc(cat)}">
          ${esc(label)}
        </button>
      `;
    })
    .join("");

  const cardsHtml = visible
    .map((item, idx) => {
      const d = drafts[item.rank] || { rating: null, note: "" };
      const host = getHost(item.url);
      const chips = d.rating ? QUICK_TAGS[d.rating] || [] : [];
      const savedClass = item.feedback
        ? item.feedback.rating === "+"
          ? "plus"
          : item.feedback.rating === "-"
          ? "minus"
          : ""
        : "";
      const savedText = item.feedback ? `saved: ${item.feedback.rating}` : "";

      return `
        <article class="entry-card ${idx === appState.focusedIndex ? "focused" : ""}" data-rank="${item.rank}">
          <div class="entry-top">
            <div class="entry-badges">
              <span class="rank-num">${item.rank}</span>
              <span class="cat-tag ${item.is_wildcard ? "wildcard" : ""}">${esc(item.category)}</span>
              ${savedText ? `<span class="saved-badge ${savedClass}">${esc(savedText)}</span>` : ""}
            </div>
            <span class="score-pill">${item.score}/10</span>
          </div>

          <h2 class="entry-title">
            <a href="${esc(item.url)}" target="_blank" rel="noopener noreferrer">
              ${esc(item.title)} ↗
            </a>
          </h2>

          <div class="entry-byline">
            <span class="entry-author">${esc(item.author)}</span>
            <span>·</span>
            <span>${esc(item.source)}</span>
            <span>·</span>
            <span class="entry-domain">${esc(host)}</span>
          </div>

          <p class="entry-why">${esc(item.why_it_passed)}</p>

          <div class="rating-bar">
            <div class="rating-row">
              <div class="rating-group" role="group" aria-label="Rate item ${item.rank}">
                <button type="button" class="rate-btn ${d.rating === "+" ? "active-plus" : ""}" data-action="rate" data-rank="${item.rank}" data-val="+">+ Signal</button>
                <button type="button" class="rate-btn ${d.rating === "-" ? "active-minus" : ""}" data-action="rate" data-rank="${item.rank}" data-val="-">− Noise</button>
                <button type="button" class="rate-btn ${d.rating === "skip" ? "active-skip" : ""}" data-action="rate" data-rank="${item.rank}" data-val="skip">Skip</button>
              </div>
              <input
                type="text"
                class="note-input"
                id="note-input-${item.rank}"
                data-rank="${item.rank}"
                value="${esc(d.note)}"
                placeholder="1-line note (why signal or noise)…"
                aria-label="Note for item ${item.rank}"
              />
            </div>

            ${chips.length ? `
              <div class="quick-tags">
                <span class="quick-tag-label">Quick note:</span>
                ${chips.map(tag => `
                  <button type="button" class="tag-chip" data-action="tag" data-rank="${item.rank}" data-tag="${esc(tag)}">+ ${esc(tag)}</button>
                `).join("")}
              </div>
            ` : ""}
          </div>
        </article>
      `;
    })
    .join("");

  const primaryActionHtml = appState.localApi
    ? `<button id="submit-local-btn" class="btn-primary" type="button" ${ratedPayload.length ? "" : "disabled"}>Save Ratings to Repo</button>`
    : gh.token
    ? `<button id="submit-gh-btn" class="btn-primary" type="button" ${ratedPayload.length ? "" : "disabled"}>Commit Ratings via GitHub Action</button>`
    : `<button id="copy-chat-primary-btn" class="btn-primary" type="button" ${ratedPayload.length ? "" : "disabled"}>Copy Ratings for Chat</button>`;

  main.innerHTML = `
    <header class="page-header">
      <div>
        <div class="kicker">Daily Discovery Radar · ${esc(digest.date)}</div>
        <h1>Top ${digest.items.length} Signal Picks</h1>
        ${digest.meta ? `<p class="header-meta">${esc(digest.meta)}</p>` : ""}
      </div>
      <div class="header-actions">
        <span class="progress-chip">${ratedPayload.length} / ${digest.items.length} rated</span>
      </div>
    </header>

    <div class="filter-bar">${filterButtons}</div>

    <section class="digest-list" aria-label="Digest items">
      ${cardsHtml}
    </section>

    <section class="submit-panel" aria-label="Submit feedback">
      <div class="submit-top">
        <div>
          <h2 class="submit-title">Feedback Payload</h2>
          <p class="submit-sub">
            ${appState.localApi
              ? "Connected to local server — saving appends to feedback.jsonl, updates people.md, and refreshes docs/data.json."
              : gh.token
              ? "GitHub PAT configured — clicking commit dispatches rate-digest.yml directly on main."
              : "Copy for Antigravity chat / CLI, or link a GitHub token in the sidebar for 1-click commits."}
          </p>
        </div>
        <span id="toast-msg" class="${appState.toast.error ? "toast error" : "toast"}">${esc(appState.toast.text)}</span>
      </div>

      <div class="payload-box" id="payload-preview">
        ${ratingString ? esc(ratingString) : "Select +, −, or Skip on any item above to prepare feedback."}
      </div>

      <div class="btn-row">
        ${primaryActionHtml}
        ${appState.localApi || gh.token ? `<button id="copy-chat-btn" class="btn-secondary" type="button" ${ratedPayload.length ? "" : "disabled"}>Copy for Chat</button>` : ""}
        <button id="copy-cli-btn" class="btn-secondary" type="button" ${ratedPayload.length ? "" : "disabled"}>Copy CLI Command</button>
        <button id="reset-draft-btn" class="btn-secondary" type="button">Reset Draft</button>
      </div>
    </section>

    <div class="kbd-hint" aria-hidden="true">
      <span><kbd>j</kbd>/<kbd>k</kbd> move</span>
      <span><kbd>+</kbd> signal</span>
      <span><kbd>-</kbd> noise</span>
      <span><kbd>s</kbd> skip</span>
    </div>
  `;

  bindDigestEvents(digest);
}

function bindDigestEvents(digest) {
  document.querySelectorAll(".filter-pill").forEach(btn => {
    btn.addEventListener("click", () => {
      appState.categoryFilter = btn.dataset.cat;
      appState.focusedIndex = 0;
      renderDigestView();
    });
  });

  document.querySelectorAll('[data-action="rate"]').forEach(btn => {
    btn.addEventListener("click", () => {
      const rank = Number(btn.dataset.rank);
      const val = btn.dataset.val;
      const cur = appState.drafts[digest.date][rank] || { rating: null, note: "" };
      cur.rating = cur.rating === val ? null : val;
      appState.drafts[digest.date][rank] = cur;
      persistDrafts(digest.date);
      renderDigestView();
    });
  });

  document.querySelectorAll(".note-input[data-rank]").forEach(input => {
    input.addEventListener("input", () => {
      const rank = Number(input.dataset.rank);
      const cur = appState.drafts[digest.date][rank] || { rating: null, note: "" };
      cur.note = input.value;
      appState.drafts[digest.date][rank] = cur;
      persistDrafts(digest.date);
      const payload = buildRatingsPayload(digest);
      const preview = document.getElementById("payload-preview");
      if (preview) {
        preview.textContent = formatRatingsString(payload) || "Select +, −, or Skip on any item above to prepare feedback.";
      }
    });
  });

  document.querySelectorAll('[data-action="tag"]').forEach(btn => {
    btn.addEventListener("click", () => {
      const rank = Number(btn.dataset.rank);
      const tag = btn.dataset.tag;
      const cur = appState.drafts[digest.date][rank] || { rating: null, note: "" };
      const existing = (cur.note || "").trim();
      if (!existing) cur.note = tag;
      else if (!existing.toLowerCase().includes(tag.toLowerCase())) cur.note = `${existing}; ${tag}`;
      appState.drafts[digest.date][rank] = cur;
      persistDrafts(digest.date);
      renderDigestView();
    });
  });

  const localBtn = document.getElementById("submit-local-btn");
  if (localBtn) {
    localBtn.addEventListener("click", async () => {
      const payload = buildRatingsPayload(digest);
      if (!payload.length) return;
      localBtn.disabled = true;
      localBtn.textContent = "Saving…";
      try {
        const resp = await fetch("/api/rate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ date: digest.date, ratings: payload })
        });
        const body = await resp.json();
        if (!resp.ok) throw new Error(body.error || `HTTP ${resp.status}`);
        appState.data = body.data;
        localStorage.removeItem(draftKey(digest.date));
        delete appState.drafts[digest.date];
        showToast(`Saved ${body.saved} rating(s) to feedback.jsonl & people.md`);
        render();
      } catch (err) {
        showToast(`Save failed: ${err.message}`, true);
        localBtn.disabled = false;
        localBtn.textContent = "Save Ratings to Repo";
      }
    });
  }

  const ghBtn = document.getElementById("submit-gh-btn");
  if (ghBtn) {
    ghBtn.addEventListener("click", async () => {
      const payload = buildRatingsPayload(digest);
      const ratingStr = formatRatingsString(payload);
      if (!ratingStr) return;
      const { repo, token } = getGhSettings();
      ghBtn.disabled = true;
      ghBtn.textContent = "Dispatching…";
      try {
        const resp = await fetch(
          `https://api.github.com/repos/${repo}/actions/workflows/rate-digest.yml/dispatches`,
          {
            method: "POST",
            headers: {
              "Accept": "application/vnd.github+json",
              "Authorization": `Bearer ${token}`,
              "Content-Type": "application/json"
            },
            body: JSON.stringify({
              ref: "main",
              inputs: { date: digest.date, ratings: ratingStr }
            })
          }
        );
        if (!resp.ok) {
          const txt = await resp.text();
          throw new Error(`GitHub ${resp.status}: ${txt.slice(0, 140)}`);
        }
        showToast("Triggered rate-digest.yml — repo will update in ~15s");
      } catch (err) {
        showToast(err.message, true);
      } finally {
        ghBtn.disabled = false;
        ghBtn.textContent = "Commit Ratings via GitHub Action";
      }
    });
  }

  const copyChat = async () => {
    const str = formatRatingsString(buildRatingsPayload(digest));
    if (!str) return;
    await copyToClipboard(`Rate ${digest.date} digest: ${str}`, "Copied ratings for chat");
  };

  document.getElementById("copy-chat-btn")?.addEventListener("click", copyChat);
  document.getElementById("copy-chat-primary-btn")?.addEventListener("click", copyChat);

  document.getElementById("copy-cli-btn")?.addEventListener("click", async () => {
    const str = formatRatingsString(buildRatingsPayload(digest));
    if (!str) return;
    const escaped = str.replace(/"/g, '\\"');
    await copyToClipboard(
      `uv run python run_digest.py rate --date ${digest.date} --ratings "${escaped}"`,
      "Copied CLI command"
    );
  });

  document.getElementById("reset-draft-btn")?.addEventListener("click", () => {
    localStorage.removeItem(draftKey(digest.date));
    delete appState.drafts[digest.date];
    showToast("Draft reset to saved state");
    renderDigestView();
  });
}

async function copyToClipboard(text, message) {
  try {
    await navigator.clipboard.writeText(text);
    showToast(message);
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    document.body.removeChild(ta);
    showToast(message);
  }
}

function renderPeopleView() {
  const main = document.getElementById("main-content");
  const recurring = appState.data?.people?.recurring || [];
  const watchlist = appState.data?.people?.watchlist || [];
  const stats = appState.data?.stats || {};

  const renderTable = (rows, showDown) => {
    if (!rows.length) {
      return `<div class="empty-state">No voices in this tier yet. Keep rating digests with <strong>+ Signal</strong> to promote authors automatically.</div>`;
    }
    return `
      <div class="data-table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>Author</th>
              <th>Sources</th>
              <th>+</th>
              ${showDown ? "<th>−</th>" : ""}
              <th>Last Seen</th>
              <th>Notes</th>
            </tr>
          </thead>
          <tbody>
            ${rows.map(r => `
              <tr>
                <td><strong>${esc(r.name)}</strong></td>
                <td>${esc((r.sources || []).join(", ") || "—")}</td>
                <td class="mono">${r.up}</td>
                ${showDown ? `<td class="mono">${r.down}</td>` : ""}
                <td class="mono">${esc(r.last_seen || "—")}</td>
                <td>${esc((r.notes || []).join("; ") || "—")}</td>
              </tr>
            `).join("")}
          </tbody>
        </table>
      </div>
    `;
  };

  main.innerHTML = `
    <header class="page-header">
      <div>
        <div class="kicker">Signal Directory</div>
        <h1>People Worth Following</h1>
        <p class="header-meta">${stats.up || 0} upvotes · ${stats.down || 0} downvotes · ${stats.skip || 0} skips across ${stats.total_digests || 0} digest(s)</p>
      </div>
    </header>

    <section class="section-block">
      <h2 class="section-heading">Recurring Voices (2+ Upvotes)</h2>
      ${renderTable(recurring, true)}
    </section>

    <section class="section-block">
      <h2 class="section-heading">Watchlist (1 Upvote)</h2>
      ${renderTable(watchlist, false)}
    </section>
  `;
}

function renderRubricView() {
  const main = document.getElementById("main-content");
  const sources = appState.data?.sources || [];
  const tasteMd = appState.data?.taste_md || "";

  main.innerHTML = `
    <header class="page-header">
      <div>
        <div class="kicker">Configuration</div>
        <h1>Taste Rubric &amp; Seeded Feeds</h1>
        <p class="header-meta">Plain-file source of truth in <code class="mono">taste.md</code> and <code class="mono">feeds.yaml</code>.</p>
      </div>
    </header>

    <section class="section-block">
      <h2 class="section-heading">Active Sources (${sources.length})</h2>
      <div class="data-table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>Source</th>
              <th>Type</th>
              <th>Default Author</th>
              <th>Focus Hint</th>
            </tr>
          </thead>
          <tbody>
            ${sources.map(s => `
              <tr>
                <td><a href="${esc(s.url)}" target="_blank" rel="noopener noreferrer"><strong>${esc(s.name)}</strong> ↗</a></td>
                <td class="mono">${esc(s.type || "rss")}${s.min_score ? ` (>${s.min_score})` : ""}</td>
                <td>${esc(s.default_author || "—")}</td>
                <td>${esc(s.category_hint || "Mixed")}</td>
              </tr>
            `).join("")}
          </tbody>
        </table>
      </div>
    </section>

    <section class="section-block">
      <h2 class="section-heading">taste.md</h2>
      <div class="prose-card">${esc(tasteMd)}</div>
    </section>
  `;
}

function render() {
  updateSidebar();
  if (appState.view === "people") renderPeopleView();
  else if (appState.view === "rubric") renderRubricView();
  else renderDigestView();
}

function bindGlobalEvents() {
  document.getElementById("theme-toggle").addEventListener("click", toggleTheme);

  document.querySelectorAll(".nav-btn").forEach(btn => {
    btn.addEventListener("click", () => {
      appState.view = btn.dataset.view;
      render();
    });
  });

  const modal = document.getElementById("settings-modal");
  const repoInput = document.getElementById("gh-repo-input");
  const tokenInput = document.getElementById("gh-token-input");

  document.getElementById("open-settings-btn").addEventListener("click", () => {
    const gh = getGhSettings();
    repoInput.value = gh.repo;
    tokenInput.value = gh.token;
    modal.hidden = false;
  });

  document.getElementById("close-settings-btn").addEventListener("click", () => {
    modal.hidden = true;
  });

  modal.addEventListener("click", e => {
    if (e.target === modal) modal.hidden = true;
  });

  document.getElementById("save-settings-btn").addEventListener("click", () => {
    localStorage.setItem("news_radar_gh_repo", repoInput.value.trim() || "shi70/news-radar");
    if (tokenInput.value.trim()) {
      localStorage.setItem("news_radar_gh_token", tokenInput.value.trim());
    }
    modal.hidden = true;
    showToast("Saved GitHub sync settings in browser");
    render();
  });

  document.getElementById("clear-settings-btn").addEventListener("click", () => {
    localStorage.removeItem("news_radar_gh_token");
    tokenInput.value = "";
    modal.hidden = true;
    showToast("Cleared GitHub token from browser");
    render();
  });

  // Keyboard shortcuts for fast triage
  document.addEventListener("keydown", e => {
    if (appState.view !== "digest") return;
    if (e.target && (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA")) return;
    const digest = currentDigest();
    if (!digest) return;
    const visible =
      appState.categoryFilter === "ALL"
        ? digest.items
        : digest.items.filter(i => i.category === appState.categoryFilter);
    if (!visible.length) return;

    if (e.key === "j") {
      appState.focusedIndex = Math.min(visible.length - 1, appState.focusedIndex + 1);
      renderDigestView();
    } else if (e.key === "k") {
      appState.focusedIndex = Math.max(0, appState.focusedIndex - 1);
      renderDigestView();
    } else if (e.key === "+" || e.key === "-" || e.key === "s") {
      const target = visible[appState.focusedIndex];
      if (!target) return;
      const rating = e.key === "s" ? "skip" : e.key;
      const cur = appState.drafts[digest.date][target.rank] || { rating: null, note: "" };
      cur.rating = cur.rating === rating ? null : rating;
      appState.drafts[digest.date][target.rank] = cur;
      persistDrafts(digest.date);
      renderDigestView();
    }
  });
}

async function bootstrap() {
  initTheme();
  bindGlobalEvents();

  try {
    const apiResp = await fetch("/api/data", { cache: "no-store" });
    if (apiResp.ok && (apiResp.headers.get("content-type") || "").includes("application/json")) {
      appState.data = await apiResp.json();
      appState.localApi = true;
    }
  } catch {}

  if (!appState.data) {
    try {
      const staticResp = await fetch("./data.json", { cache: "no-store" });
      if (!staticResp.ok) throw new Error(`HTTP ${staticResp.status}`);
      appState.data = await staticResp.json();
      appState.localApi = false;
    } catch (err) {
      document.getElementById("main-content").innerHTML = `
        <div class="empty-state">
          Could not load <code class="mono">data.json</code> (${esc(err.message)}).
          Run <code class="mono">uv run python run_digest.py build-ui</code> or <code class="mono">uv run python run_digest.py serve</code>.
        </div>
      `;
      return;
    }
  }

  appState.selectedDate = appState.data.digests?.[0]?.date || null;
  render();
}

bootstrap();
