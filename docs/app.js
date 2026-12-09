/* News Radar Web UI Controller — Daily Digest, Clip External Links, Evening Learning Session */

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
  promoteLikedOnSave: true,
  drafts: {}, // { [date]: { [rank]: { rating, note } } }
  takeaways: {}, // { [itemId]: string }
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
  const globalEl = document.getElementById("global-toast");
  if (globalEl) {
    globalEl.textContent = text;
    globalEl.className = isError ? "global-toast error" : "global-toast";
    globalEl.hidden = !text;
  }
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => {
    appState.toast = { text: "", error: false };
    const t = document.getElementById("toast-msg");
    if (t) t.textContent = "";
    const g = document.getElementById("global-toast");
    if (g) g.hidden = true;
  }, 5500);
}

const PENDING_CLIPS_KEY = "news_radar_pending_clips";
const PENDING_CLIP_TTL_MS = 10 * 60 * 1000;

function loadPendingClips() {
  try {
    const raw = JSON.parse(localStorage.getItem(PENDING_CLIPS_KEY) || "[]");
    if (!Array.isArray(raw)) return [];
    const now = Date.now();
    const fresh = raw.filter(c => c && c.url && now - (c.createdAt || 0) < PENDING_CLIP_TTL_MS);
    if (fresh.length !== raw.length) {
      localStorage.setItem(PENDING_CLIPS_KEY, JSON.stringify(fresh));
    }
    return fresh;
  } catch {
    return [];
  }
}

function savePendingClip(clip) {
  const list = loadPendingClips().filter(c => c.url !== clip.url);
  list.unshift({ ...clip, createdAt: Date.now() });
  try {
    localStorage.setItem(PENDING_CLIPS_KEY, JSON.stringify(list.slice(0, 20)));
  } catch {}
}

function removePendingClipByUrl(url) {
  const list = loadPendingClips().filter(c => c.url !== url);
  try {
    localStorage.setItem(PENDING_CLIPS_KEY, JSON.stringify(list));
  } catch {}
}

function mergePendingClipsIntoData(data) {
  if (!data || appState.localApi) return data;
  const pending = loadPendingClips();
  if (!pending.length) return data;
  data.clips = data.clips || [];
  data.queue = data.queue || { active: [], completed: [] };
  data.stats = data.stats || {};

  const knownClipUrls = new Set(data.clips.map(c => c.url));
  const knownQueueUrls = new Set([
    ...(data.queue.active || []).map(q => q.url),
    ...(data.queue.completed || []).map(q => q.url)
  ]);

  const stillPending = [];
  for (const p of pending) {
    const syncedClip = knownClipUrls.has(p.url);
    const syncedQueue = !p.add_to_queue || knownQueueUrls.has(p.url);
    if (syncedClip && syncedQueue) {
      continue; // Already persisted in data.json!
    }
    stillPending.push(p);
    if (!syncedClip) {
      data.clips.unshift({
        id: p.id,
        timestamp: p.timestamp,
        date: p.date,
        title: p.title,
        url: p.url,
        author: p.author,
        source: p.source,
        category: p.category,
        note: p.note || "Syncing via GitHub Action…"
      });
      data.stats.manual_clips = (data.stats.manual_clips || 0) + 1;
    }
    if (p.add_to_queue && !knownQueueUrls.has(p.url)) {
      data.queue.active.unshift({
        id: p.id,
        title: p.title,
        url: p.url,
        author: p.author,
        source: p.source,
        category: p.category,
        origin: "manual_clip",
        digest_date: p.date,
        note: p.note || "Syncing via GitHub Action…",
        why_it_passed: "",
        takeaway: ""
      });
    }
  }
  try {
    localStorage.setItem(PENDING_CLIPS_KEY, JSON.stringify(stillPending));
  } catch {}
  return data;
}

async function watchGitHubWorkflowRun(workflowFile, dispatchedAtMs, onFailUrl = null) {
  const { repo, token } = getGhSettings();
  if (!token || appState.localApi) return;
  const delays = [8000, 16000, 26000, 40000, 58000];
  let finished = false;
  for (const delay of delays) {
    setTimeout(async () => {
      if (finished) return;
      try {
        const resp = await fetch(
          `https://api.github.com/repos/${repo}/actions/workflows/${workflowFile}/runs?per_page=3`,
          {
            headers: {
              Accept: "application/vnd.github+json",
              Authorization: `Bearer ${token}`,
              "X-GitHub-Api-Version": "2022-11-28"
            },
            cache: "no-store"
          }
        );
        if (!resp.ok) return;
        const body = await resp.json();
        const run = (body.workflow_runs || []).find(
          r => new Date(r.created_at).getTime() >= dispatchedAtMs - 15000
        );
        if (!run || run.status !== "completed") return;
        finished = true;
        if (run.conclusion === "success") {
          showToast(`Synced via ${workflowFile}! Refreshing page data…`);
          scheduleStaticRefresh([5000, 20000, 45000]);
        } else {
          if (onFailUrl) removePendingClipByUrl(onFailUrl);
          showToast(
            `GitHub Action ${workflowFile} ended with "${run.conclusion}" — check ${repo} Actions tab.`,
            true
          );
        }
      } catch {}
    }, delay);
  }
}

async function dispatchGitHubWorkflow(workflowFile, inputs, onFailUrl = null) {
  const { repo, token } = getGhSettings();
  if (!token) throw new Error("No GitHub token configured in GitHub sync settings.");
  const dispatchedAtMs = Date.now();
  const resp = await fetch(
    `https://api.github.com/repos/${repo}/actions/workflows/${workflowFile}/dispatches`,
    {
      method: "POST",
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${token}`,
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json"
      },
      body: JSON.stringify({ ref: "main", inputs })
    }
  );
  if (!resp.ok) {
    const txt = await resp.text();
    let msg = txt.slice(0, 180);
    try {
      const parsed = JSON.parse(txt);
      if (parsed.message) msg = parsed.message;
    } catch {}
    if (resp.status === 401) {
      throw new Error("GitHub 401: Invalid or expired PAT. Re-save your token in GitHub sync settings.");
    }
    if (resp.status === 403 || resp.status === 404) {
      throw new Error(`GitHub ${resp.status} (${msg}): Ensure your PAT has access to ${repo} with Actions: Read and write.`);
    }
    throw new Error(`GitHub ${resp.status}: ${msg}`);
  }
  watchGitHubWorkflowRun(workflowFile, dispatchedAtMs, onFailUrl);
  scheduleStaticRefresh();
}

function scheduleStaticRefresh(delays = [25000, 55000, 90000]) {
  if (appState.localApi) return;
  delays.forEach(delay => {
    setTimeout(async () => {
      try {
        const resp = await fetch(`./data.json?t=${Date.now()}`, { cache: "no-store" });
        if (resp.ok) {
          appState.data = mergePendingClipsIntoData(await resp.json());
          render();
        }
      } catch {}
    }, delay);
  });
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
  document.getElementById("count-queue").textContent = String(data.queue?.active?.length ?? 0);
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
  const likedCount = ratedPayload.filter(r => r.rating === "+").length;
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

      let queueBtnHtml = `<button type="button" class="queue-pill-btn" data-action="queue-item" data-rank="${item.rank}">→ Evening</button>`;
      if (item.queue_status === "queued") {
        queueBtnHtml = `<button type="button" class="queue-pill-btn queued" data-action="open-evening">In Evening ✓</button>`;
      } else if (item.queue_status === "done") {
        queueBtnHtml = `<button type="button" class="queue-pill-btn done" data-action="open-evening">Learned ✓</button>`;
      }

      return `
        <article class="entry-card ${idx === appState.focusedIndex ? "focused" : ""}" data-rank="${item.rank}">
          <div class="entry-top">
            <div class="entry-badges">
              <span class="rank-num">${item.rank}</span>
              <span class="cat-tag ${item.is_wildcard ? "wildcard" : ""}">${esc(item.category)}</span>
              ${savedText ? `<span class="saved-badge ${savedClass}">${esc(savedText)}</span>` : ""}
            </div>
            <div class="entry-right-meta">
              ${queueBtnHtml}
              <span class="score-pill">${item.score}/10</span>
            </div>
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
          <h2 class="submit-title">Finish Digest &amp; Queue Evening Learning</h2>
          <p class="submit-sub">
            ${appState.localApi
              ? "Ratings train future Gemini recommendations directly via Learned Taste Memory."
              : gh.token
              ? "GitHub PAT configured — clicking commit updates feedback.jsonl, people.md, and your evening queue."
              : "Copy for Antigravity chat / CLI, or link a GitHub token in the sidebar for 1-click commits."}
          </p>
        </div>
        <span id="toast-msg" class="${appState.toast.error ? "toast error" : "toast"}">${esc(appState.toast.text)}</span>
      </div>

      <label class="checkbox-row">
        <input id="promote-liked-checkbox" type="checkbox" ${appState.promoteLikedOnSave ? "checked" : ""} />
        <span>Also move all <strong>+ Signal</strong> picks (${likedCount}) into tonight's <strong>Evening Learning Session</strong></span>
      </label>

      <div class="payload-box" id="payload-preview">
        ${ratingString ? esc(ratingString) : "Select +, −, or Skip on any item above to prepare feedback."}
      </div>

      <div class="btn-row">
        ${primaryActionHtml}
        <button id="promote-now-btn" class="btn-secondary" type="button" ${likedCount ? "" : "disabled"}>Send ${likedCount} `+` to Evening Session</button>
        ${appState.localApi || gh.token ? `<button id="copy-chat-btn" class="btn-secondary" type="button" ${ratedPayload.length ? "" : "disabled"}>Copy for Chat</button>` : ""}
        <button id="copy-cli-btn" class="btn-secondary" type="button" ${ratedPayload.length ? "" : "disabled"}>Copy CLI</button>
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

  document.getElementById("promote-liked-checkbox")?.addEventListener("change", e => {
    appState.promoteLikedOnSave = e.target.checked;
  });

  document.querySelectorAll('[data-action="open-evening"]').forEach(btn => {
    btn.addEventListener("click", () => {
      appState.view = "evening";
      render();
    });
  });

  document.querySelectorAll('[data-action="queue-item"]').forEach(btn => {
    btn.addEventListener("click", async () => {
      const rank = Number(btn.dataset.rank);
      await promoteRanksToEvening(digest.date, [rank]);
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

  document.getElementById("promote-now-btn")?.addEventListener("click", async () => {
    const likedRanks = buildRatingsPayload(digest)
      .filter(r => r.rating === "+")
      .map(r => r.rank);
    if (!likedRanks.length) return;
    await promoteRanksToEvening(digest.date, likedRanks);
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
          body: JSON.stringify({
            date: digest.date,
            ratings: payload,
            promote_liked: appState.promoteLikedOnSave
          })
        });
        const body = await resp.json();
        if (!resp.ok) throw new Error(body.error || `HTTP ${resp.status}`);
        appState.data = body.data;
        localStorage.removeItem(draftKey(digest.date));
        delete appState.drafts[digest.date];
        const msg = appState.promoteLikedOnSave
          ? `Saved ${body.saved} rating(s) & moved + picks to Evening Session`
          : `Saved ${body.saved} rating(s) to feedback.jsonl & people.md`;
        showToast(msg);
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
      ghBtn.disabled = true;
      ghBtn.textContent = "Dispatching…";
      try {
        await dispatchGitHubWorkflow("rate-digest.yml", {
          date: digest.date,
          ratings: ratingStr,
          queue_liked: appState.promoteLikedOnSave ? "true" : "false"
        });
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
    const suffix = appState.promoteLikedOnSave ? " and move + items to evening session" : "";
    await copyToClipboard(`Rate ${digest.date} digest${suffix}: ${str}`, "Copied ratings for chat");
  };

  document.getElementById("copy-chat-btn")?.addEventListener("click", copyChat);
  document.getElementById("copy-chat-primary-btn")?.addEventListener("click", copyChat);

  document.getElementById("copy-cli-btn")?.addEventListener("click", async () => {
    const str = formatRatingsString(buildRatingsPayload(digest));
    if (!str) return;
    const escaped = str.replace(/"/g, '\\"');
    const flag = appState.promoteLikedOnSave ? " --queue-liked" : "";
    await copyToClipboard(
      `uv run python run_digest.py rate --date ${digest.date} --ratings "${escaped}"${flag}`,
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

async function promoteRanksToEvening(date, ranks) {
  const gh = getGhSettings();
  if (appState.localApi) {
    try {
      const resp = await fetch("/api/queue", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "promote", date, ranks })
      });
      const body = await resp.json();
      if (!resp.ok) throw new Error(body.error || `HTTP ${resp.status}`);
      appState.data = body.data;
      showToast(
        body.added > 0
          ? `Added ${body.added} item(s) to tonight's Evening Session`
          : "Already in Evening Session"
      );
      render();
    } catch (err) {
      showToast(`Queue failed: ${err.message}`, true);
    }
    return;
  }

  if (gh.token) {
    try {
      await dispatchGitHubWorkflow("queue-action.yml", {
        action: "promote",
        date,
        ranks: ranks.join(",")
      });
      showToast("Dispatched queue-action.yml — Evening Session updating");
    } catch (err) {
      showToast(err.message, true);
    }
    return;
  }

  await copyToClipboard(
    `uv run python run_digest.py queue promote --date ${date} --ranks ${ranks.join(",")}`,
    "Copied queue promote CLI command"
  );
}

function renderEveningView() {
  const main = document.getElementById("main-content");
  const active = appState.data?.queue?.active || [];
  const completed = appState.data?.queue?.completed || [];

  const activeHtml = active.length
    ? active
        .map((item, idx) => {
          const host = getHost(item.url);
          const originBadge =
            item.origin === "manual_clip"
              ? "Clipped Link"
              : item.digest_date
              ? `Digest · ${item.digest_date}`
              : "Digest";
          const noteText = item.note || item.why_it_passed || "";
          const takeawayVal = appState.takeaways[item.id] ?? item.takeaway ?? "";

          return `
            <article class="entry-card" data-queue-id="${esc(item.id)}">
              <div class="entry-top">
                <div class="entry-badges">
                  <span class="rank-num">${idx + 1}</span>
                  <span class="cat-tag ${item.category === "Wild Card" ? "wildcard" : ""}">${esc(item.category)}</span>
                  <span class="saved-badge plus">${esc(originBadge)}</span>
                </div>
                <span class="mono" style="font-size:0.74rem;color:var(--text-muted);">${esc(item.id)}</span>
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

              ${noteText ? `<p class="entry-why">${esc(noteText)}</p>` : ""}

              <div class="rating-bar">
                <div class="rating-row">
                  <input
                    type="text"
                    class="note-input"
                    data-takeaway-id="${esc(item.id)}"
                    value="${esc(takeawayVal)}"
                    placeholder="Key takeaway (feeds back into taste memory)…"
                    aria-label="Key takeaway for ${esc(item.title)}"
                  />
                  <div class="rating-group">
                    <button type="button" class="btn-primary" data-q-action="done" data-id="${esc(item.id)}">Mark Learned ✓</button>
                    <button type="button" class="btn-secondary" data-q-action="remove" data-id="${esc(item.id)}">Remove</button>
                  </div>
                </div>
              </div>
            </article>
          `;
        })
        .join("")
    : `
      <div class="empty-state">
        Tonight's learning queue is empty. Mark picks <strong>+ Signal</strong> on your Daily Digest and send them here, or click <strong>+ Clip External Link</strong> to add something from outside your feeds.
      </div>
    `;

  const completedHtml = completed.length
    ? `<div class="digest-list">${completed
        .map(item => {
          const doneDay = (item.completed_at || item.updated_at || "").slice(0, 10);
          return `
            <div class="completed-item">
              <div class="completed-top">
                <a class="completed-title" href="${esc(item.url)}" target="_blank" rel="noopener noreferrer">${esc(item.title)} ↗</a>
                <span class="mono" style="font-size:0.74rem;color:var(--text-muted);">${esc(doneDay)} · ${esc(item.author)}</span>
              </div>
              ${item.takeaway ? `<p class="completed-takeaway">${esc(item.takeaway)}</p>` : ""}
            </div>
          `;
        })
        .join("")}</div>`
    : `<div class="empty-state">No completed sessions yet.</div>`;

  main.innerHTML = `
    <header class="page-header">
      <div>
        <div class="kicker">Deep Reading Queue</div>
        <h1>Evening Learning Session</h1>
        <p class="header-meta">${active.length} queued for tonight · ${completed.length} learned · Takeaways automatically train future recommendations.</p>
      </div>
      <div class="header-actions">
        <span id="toast-msg" class="${appState.toast.error ? "toast error" : "toast"}">${esc(appState.toast.text)}</span>
      </div>
    </header>

    <section class="section-block">
      <h2 class="section-heading">Tonight's Queue (${active.length})</h2>
      <div class="digest-list">${activeHtml}</div>
    </section>

    <section class="section-block">
      <h2 class="section-heading">Completed Archive (${completed.length})</h2>
      ${completedHtml}
    </section>
  `;

  document.querySelectorAll("[data-takeaway-id]").forEach(input => {
    input.addEventListener("input", () => {
      appState.takeaways[input.dataset.takeawayId] = input.value;
    });
  });

  document.querySelectorAll("[data-q-action]").forEach(btn => {
    btn.addEventListener("click", async () => {
      const action = btn.dataset.qAction;
      const id = btn.dataset.id;
      const takeaway = (appState.takeaways[id] || "").trim();
      const gh = getGhSettings();

      if (appState.localApi) {
        btn.disabled = true;
        try {
          const resp = await fetch("/api/queue", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ action, id, takeaway })
          });
          const body = await resp.json();
          if (!resp.ok) throw new Error(body.error || `HTTP ${resp.status}`);
          appState.data = body.data;
          delete appState.takeaways[id];
          showToast(action === "done" ? "Marked learned & updated taste memory" : "Removed from queue");
          render();
        } catch (err) {
          showToast(err.message, true);
          btn.disabled = false;
        }
        return;
      }

      if (gh.token) {
        try {
          await dispatchGitHubWorkflow("queue-action.yml", {
            action,
            item_id: id,
            takeaway
          });
          showToast(`Dispatched ${action} via GitHub Action`);
        } catch (err) {
          showToast(err.message, true);
        }
        return;
      }

      const cmd =
        action === "done"
          ? `uv run python run_digest.py queue done ${id}${takeaway ? ` --takeaway "${takeaway.replace(/"/g, '\\"')}"` : ""}`
          : `uv run python run_digest.py queue remove ${id}`;
      await copyToClipboard(cmd, "Copied queue CLI command");
    });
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
      return `<div class="empty-state">No voices in this tier yet. Upvote digest picks or clip external links to promote authors automatically.</div>`;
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
        <p class="header-meta">${stats.up || 0} digest upvotes · ${stats.manual_clips || 0} clipped links · ${stats.down || 0} downvotes across ${stats.total_digests || 0} digest(s)</p>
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
  const prunedSources = appState.data?.pruned_sources || [];
  const clips = appState.data?.clips || [];
  const tasteMd = appState.data?.taste_md || "";

  const clipsHtml = clips.length
    ? `
      <div class="data-table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>Title</th>
              <th>Author / Source</th>
              <th>Category</th>
              <th>Note</th>
            </tr>
          </thead>
          <tbody>
            ${clips.map(c => `
              <tr>
                <td><a href="${esc(c.url)}" target="_blank" rel="noopener noreferrer"><strong>${esc(c.title)}</strong> ↗</a></td>
                <td>${esc(c.author)} · ${esc(c.source)}</td>
                <td class="mono">${esc(c.category)}</td>
                <td>${esc(c.note || "—")}</td>
              </tr>
            `).join("")}
          </tbody>
        </table>
      </div>
    `
    : `<div class="empty-state">No external links clipped yet. Click <strong>+ Clip External Link</strong> in the sidebar to feed links from anywhere into your recommendation model.</div>`;

  const prunedHtml = prunedSources.length
    ? `
      <section class="section-block">
        <h2 class="section-heading">Auto-Pruned Sources (${prunedSources.length})</h2>
        <div class="data-table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>Source</th>
                <th>Pruned Date</th>
                <th>Reason</th>
              </tr>
            </thead>
            <tbody>
              ${prunedSources.map(p => `
                <tr>
                  <td><strong>${esc(p.name)}</strong></td>
                  <td class="mono">${esc((p.pruned_at || "").slice(0, 10) || "—")}</td>
                  <td>${esc(p.pruned_reason || "Consistently rated noise/skip")}</td>
                </tr>
              `).join("")}
            </tbody>
          </table>
        </div>
      </section>
    `
    : "";

  main.innerHTML = `
    <header class="page-header">
      <div>
        <div class="kicker">Recommendation Model</div>
        <h1>Taste Rubric, Clips &amp; Feeds</h1>
        <p class="header-meta">Sources with 5+ rated items and ≤15% signal (0 recent +) are automatically moved to <code class="mono">pruned_sources</code> in <code class="mono">feeds.yaml</code>.</p>
      </div>
    </header>

    <section class="section-block">
      <h2 class="section-heading">Externally Clipped Taste Exemplars (${clips.length})</h2>
      ${clipsHtml}
    </section>

    <section class="section-block">
      <h2 class="section-heading">Active Seeded Feeds (${sources.length})</h2>
      <div class="data-table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>Source</th>
              <th>Type</th>
              <th>Focus</th>
              <th>Feedback Health</th>
            </tr>
          </thead>
          <tbody>
            ${sources.map(s => {
              const typeLabel =
                s.type === "hackernews"
                  ? `hackernews (>${s.min_score || 100})`
                  : s.type === "lobsters"
                  ? `lobsters (≥${s.min_score || 15})`
                  : s.type === "hf_papers"
                  ? `hf_papers (≥${s.min_upvotes || 15})`
                  : s.type === "x"
                  ? `x API v2 (≥${s.min_likes || 0} likes)`
                  : s.type || "rss";
              const linkCell = s.url
                ? `<a href="${esc(s.url)}" target="_blank" rel="noopener noreferrer"><strong>${esc(s.name)}</strong> ↗</a>`
                : `<strong>${esc(s.name)}</strong>`;
              const h = s.health || { up: 0, down: 0, skip: 0, total: 0, status: "new" };
              const healthText =
                h.total === 0
                  ? `<span class="saved-badge">new</span>`
                  : `<span class="saved-badge ${h.status === "watch" ? "minus" : "plus"}">${h.up}+ / ${h.down}− / ${h.skip}s${h.status === "watch" ? " · watch" : ""}</span>`;
              return `
                <tr>
                  <td>${linkCell}</td>
                  <td class="mono">${esc(typeLabel)}</td>
                  <td>${esc(s.category_hint || "Mixed")}</td>
                  <td>${healthText}</td>
                </tr>
              `;
            }).join("")}
          </tbody>
        </table>
      </div>
    </section>

    ${prunedHtml}

    <section class="section-block">
      <h2 class="section-heading">taste.md</h2>
      <div class="prose-card">${esc(tasteMd)}</div>
    </section>
  `;
}

function render() {
  updateSidebar();
  if (appState.view === "evening") renderEveningView();
  else if (appState.view === "people") renderPeopleView();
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

  // Clip External Link Modal
  const clipModal = document.getElementById("clip-modal");
  const clipUrl = document.getElementById("clip-url-input");
  const clipTitle = document.getElementById("clip-title-input");
  const clipAuthor = document.getElementById("clip-author-input");
  const clipCategory = document.getElementById("clip-category-input");
  const clipNote = document.getElementById("clip-note-input");
  const clipQueue = document.getElementById("clip-queue-checkbox");
  const clipStatus = document.getElementById("clip-modal-status");
  const clipNoPatBanner = document.getElementById("clip-no-pat-banner");
  const submitClipBtn = document.getElementById("submit-clip-btn");

  const setClipStatus = (msg, isError = false) => {
    clipStatus.textContent = msg;
    clipStatus.className = isError ? "field-hint toast-inline error" : "field-hint toast-inline";
  };

  const refreshClipModalMode = () => {
    const gh = getGhSettings();
    const hasSync = appState.localApi || Boolean(gh.token);
    if (clipNoPatBanner) clipNoPatBanner.hidden = hasSync;
    submitClipBtn.textContent = appState.localApi
      ? "Save Link"
      : gh.token
      ? "Save Link via GitHub"
      : "Copy for Chat";
  };

  document.getElementById("open-clip-btn").addEventListener("click", () => {
    setClipStatus("");
    refreshClipModalMode();
    clipModal.hidden = false;
    clipUrl.focus();
  });

  document.getElementById("clip-open-settings-btn")?.addEventListener("click", () => {
    clipModal.hidden = true;
    document.getElementById("open-settings-btn").click();
  });

  document.getElementById("close-clip-btn").addEventListener("click", () => {
    clipModal.hidden = true;
  });

  clipModal.addEventListener("click", e => {
    if (e.target === clipModal) clipModal.hidden = true;
  });

  const normalizeInputUrl = raw => {
    const trimmed = raw.trim();
    if (!trimmed) return "";
    return /^https?:\/\//i.test(trimmed) ? trimmed : `https://${trimmed}`;
  };

  const buildClipCli = () => {
    const u = normalizeInputUrl(clipUrl.value);
    const parts = [`uv run python run_digest.py clip --url "${u.replace(/"/g, '\\"')}"`];
    if (clipTitle.value.trim()) parts.push(`--title "${clipTitle.value.trim().replace(/"/g, '\\"')}"`);
    if (clipAuthor.value.trim()) parts.push(`--author "${clipAuthor.value.trim().replace(/"/g, '\\"')}"`);
    if (clipCategory.value) parts.push(`--category "${clipCategory.value}"`);
    if (clipNote.value.trim()) parts.push(`--note "${clipNote.value.trim().replace(/"/g, '\\"')}"`);
    if (!clipQueue.checked) parts.push("--no-queue");
    return parts.join(" ");
  };

  document.getElementById("copy-clip-cli-btn").addEventListener("click", async () => {
    if (!clipUrl.value.trim()) {
      setClipStatus("Enter a URL first.", true);
      return;
    }
    await copyToClipboard(buildClipCli(), "Copied clip CLI command");
    setClipStatus("Copied CLI command to clipboard.");
  });

  submitClipBtn.addEventListener("click", async () => {
    const url = normalizeInputUrl(clipUrl.value);
    try {
      const parsed = new URL(url);
      if (!["http:", "https:"].includes(parsed.protocol)) throw new Error("bad scheme");
    } catch {
      setClipStatus("Please enter a valid URL (e.g. https://example.com/post).", true);
      return;
    }
    const payload = {
      url,
      title: clipTitle.value.trim(),
      author: clipAuthor.value.trim(),
      category: clipCategory.value,
      note: clipNote.value.trim(),
      add_to_queue: clipQueue.checked
    };
    const gh = getGhSettings();

    if (appState.localApi) {
      submitClipBtn.disabled = true;
      submitClipBtn.textContent = "Saving…";
      setClipStatus("Fetching metadata and saving…");
      try {
        const resp = await fetch("/api/clip", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload)
        });
        const body = await resp.json();
        if (!resp.ok) throw new Error(body.error || `HTTP ${resp.status}`);
        appState.data = body.data;
        clipUrl.value = "";
        clipTitle.value = "";
        clipAuthor.value = "";
        clipNote.value = "";
        clipModal.hidden = true;
        if (payload.add_to_queue) appState.view = "evening";
        showToast(`Clipped "${body.clipped.title}" into taste model`);
        render();
      } catch (err) {
        setClipStatus(err.message, true);
      } finally {
        submitClipBtn.disabled = false;
        refreshClipModalMode();
      }
      return;
    }

    if (gh.token) {
      submitClipBtn.disabled = true;
      submitClipBtn.textContent = "Dispatching…";
      setClipStatus("Triggering clip-link.yml on GitHub Actions…");
      try {
        await dispatchGitHubWorkflow(
          "clip-link.yml",
          {
            url: payload.url,
            title: payload.title,
            author: payload.author,
            category: payload.category,
            note: payload.note,
            add_to_queue: payload.add_to_queue ? "true" : "false"
          },
          payload.url
        );
        // Persist optimistically in localStorage so refreshing during GitHub Pages deploy (~30-60s) keeps it visible.
        const host = getHost(payload.url);
        const nowIso = new Date().toISOString();
        savePendingClip({
          id: `sync-${Date.now().toString(36)}`,
          timestamp: nowIso,
          date: nowIso.slice(0, 10),
          title: payload.title || host,
          url: payload.url,
          author: payload.author || host,
          source: host,
          category: payload.category,
          note: payload.note,
          add_to_queue: payload.add_to_queue
        });
        mergePendingClipsIntoData(appState.data);
        if (payload.add_to_queue) {
          appState.view = "evening";
        }
        clipUrl.value = "";
        clipTitle.value = "";
        clipAuthor.value = "";
        clipNote.value = "";
        clipModal.hidden = true;
        showToast("Clipped! GitHub Action is committing to main (~30-45s for Pages refresh).");
        render();
      } catch (err) {
        setClipStatus(err.message, true);
        showToast(err.message, true);
      } finally {
        submitClipBtn.disabled = false;
        refreshClipModalMode();
      }
      return;
    }

    await copyToClipboard(
      `Clip this link to my taste model${payload.add_to_queue ? " and evening session" : ""}: ${payload.url}${payload.note ? ` (${payload.note})` : ""}`,
      "Copied for chat — paste in Antigravity or link a GitHub PAT for 1-click saves"
    );
    setClipStatus("Copied for chat! To save directly from this page, click 'Link GitHub PAT →' above.");
  });

  // Settings Modal
  const modal = document.getElementById("settings-modal");
  const repoInput = document.getElementById("gh-repo-input");
  const tokenInput = document.getElementById("gh-token-input");
  const settingsStatus = document.getElementById("settings-modal-status");
  const saveSettingsBtn = document.getElementById("save-settings-btn");

  const setSettingsStatus = (msg, isError = false) => {
    if (!settingsStatus) return;
    settingsStatus.textContent = msg;
    settingsStatus.className = isError ? "field-hint toast-inline error" : "field-hint toast-inline";
  };

  document.getElementById("open-settings-btn").addEventListener("click", () => {
    const gh = getGhSettings();
    repoInput.value = gh.repo;
    tokenInput.value = gh.token;
    setSettingsStatus(gh.token ? "Token currently saved in this browser." : "");
    modal.hidden = false;
  });

  document.getElementById("close-settings-btn").addEventListener("click", () => {
    modal.hidden = true;
  });

  modal.addEventListener("click", e => {
    if (e.target === modal) modal.hidden = true;
  });

  saveSettingsBtn.addEventListener("click", async () => {
    const repo = repoInput.value.trim() || "shi70/news-radar";
    const token = tokenInput.value.trim();
    localStorage.setItem("news_radar_gh_repo", repo);
    if (!token) {
      setSettingsStatus("Paste a GitHub PAT with Actions: Read and write.", true);
      return;
    }
    saveSettingsBtn.disabled = true;
    saveSettingsBtn.textContent = "Verifying…";
    setSettingsStatus("Checking GitHub Actions access…");
    try {
      const resp = await fetch(
        `https://api.github.com/repos/${repo}/actions/workflows/clip-link.yml`,
        {
          headers: {
            Accept: "application/vnd.github+json",
            Authorization: `Bearer ${token}`,
            "X-GitHub-Api-Version": "2022-11-28"
          }
        }
      );
      if (!resp.ok) {
        const txt = await resp.text();
        let detail = txt.slice(0, 120);
        try {
          detail = JSON.parse(txt).message || detail;
        } catch {}
        throw new Error(`GitHub ${resp.status} (${detail}) — ensure PAT has access to ${repo} with Actions: Read and write.`);
      }
      localStorage.setItem("news_radar_gh_token", token);
      modal.hidden = true;
      showToast(`Connected to ${repo} — 1-click saves active!`);
      render();
    } catch (err) {
      setSettingsStatus(err.message, true);
    } finally {
      saveSettingsBtn.disabled = false;
      saveSettingsBtn.textContent = "Verify & Save";
    }
  });

  document.getElementById("clear-settings-btn").addEventListener("click", () => {
    localStorage.removeItem("news_radar_gh_token");
    tokenInput.value = "";
    setSettingsStatus("Cleared token from browser.");
    modal.hidden = true;
    showToast("Cleared GitHub token from browser");
    render();
  });

  // Keyboard shortcuts for modals & fast digest triage
  document.addEventListener("keydown", e => {
    if (e.key === "Escape") {
      if (!clipModal.hidden) clipModal.hidden = true;
      if (!modal.hidden) modal.hidden = true;
      return;
    }
    if (appState.view !== "digest") return;
    if (!clipModal.hidden || !modal.hidden) return;
    if (e.target && (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA" || e.target.tagName === "SELECT")) return;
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
      const staticResp = await fetch(`./data.json?t=${Date.now()}`, { cache: "no-store" });
      if (!staticResp.ok) throw new Error(`HTTP ${staticResp.status}`);
      appState.localApi = false;
      appState.data = mergePendingClipsIntoData(await staticResp.json());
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
