"use strict";

// ---------- helpers ----------
const $ = (sel) => document.querySelector(sel);

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
  return data;
}

let toastTimer = null;
function toast(msg, isError = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.toggle("error", isError);
  t.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.add("hidden"), 4000);
}

function fmtDate(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  return isNaN(d) ? iso : d.toLocaleString(undefined, {
    year: "numeric", month: "short", day: "numeric",
    hour: "2-digit", minute: "2-digit",
  });
}

function fmtCount(n) {
  if (n == null) return "—";
  if (n >= 1e6) return (n / 1e6).toFixed(1) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + "k";
  return String(n);
}

function mediaSrc(path) {
  if (!path) return null;
  // DB paths are stored relative to the data dir ("media/..."); the web
  // route already serves from data/media, so strip the prefix.
  const clean = path.replace(/\\/g, "/").replace(/^media\//, "");
  return "/media/" + encodeURI(clean);
}

function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}


// ---------- state ----------
const state = {
  sources: [],
  currentSource: null,
  postsOffset: 0,
  tagFilter: "",
  topicFilter: "",
  commentSort: "oldest",
  selectedPosts: new Set(),   // post ids checked for selective refresh
  selectionActive: false,     // true once the user unchecks the All toggle
  pollTimer: null,
};

function dateParams() {
  // Build the query-string date filter from the controls, posts and comments share the shape
  const mode = $("#dateMode") ? $("#dateMode").value : "all";
  const a = $("#dateA") ? $("#dateA").value : "";
  const b = $("#dateB") ? $("#dateB").value : "";
  const p = new URLSearchParams();
  if (mode === "on" && a) p.set("on", a);
  else if (mode === "after" && a) p.set("after", a);
  else if (mode === "before" && a) p.set("before", a);
  else if (mode === "between") {
    if (a) p.set("after", a);
    if (b) p.set("before", b);
  }
  return p;
}

function syncDateVisibility() {
  const mode = $("#dateMode").value;
  const showA = mode !== "all";
  $("#dateA").classList.toggle("hidden", !showA);
  $("#dateB").classList.toggle("hidden", mode !== "between");
  $("#dateSep").classList.toggle("hidden", mode !== "between");
  $("#dateClear").classList.toggle("hidden", !showA);
}

// ---------- status ----------
async function loadStatus() {
  try {
    const s = await api("/api/status");
    const ig = s.instagram || {};
    const fb = s.facebook || {};
    const igChip = $("#chipIg");
    const fbChip = $("#chipFb");
    if (ig.logged_in) {
      igChip.textContent = "Instagram: " + (ig.username || "session saved");
      igChip.className = "chip ok";
      $("#igStatus").textContent = "Logged in as @" + (ig.username || "");
      $("#igStatus").className = "status-line ok";
      $("#igLogout").classList.remove("hidden");
    } else {
      igChip.textContent = "Instagram: not logged in";
      igChip.className = "chip bad";
      $("#igStatus").textContent = "";
      $("#igLogout").classList.add("hidden");
    }
    if (fb.configured) {
      const me = fb.me;
      fbChip.textContent = "Facebook: " + (me ? me.name : "token saved");
      fbChip.className = "chip ok";
      $("#fbStatus").textContent = me ? "Token OK — " + me.name : "Token saved";
      $("#fbStatus").className = "status-line ok";
      loadFbPages();
    } else {
      fbChip.textContent = "Facebook: guest mode";
      fbChip.className = "chip";
      $("#fbStatus").textContent = "No token — public pages archive in guest mode (no login needed)";
      $("#fbStatus").className = "status-line";
    }
  } catch (e) {
    toast(e.message, true);
  }
}

async function loadFbPages() {
  try {
    const d = await api("/api/fb/pages");
    const box = $("#fbPages");
    box.innerHTML = "";
    (d.pages || []).forEach((p) => {
      const pill = document.createElement("span");
      pill.className = "page-pill";
      pill.textContent = p.name;
      pill.title = "id: " + p.id;
      box.appendChild(pill);
    });
  } catch (e) { /* ignore */ }
}

// ---------- settings forms ----------
$("#igLogout").addEventListener("click", async () => {
  if (!confirm("Log out of Instagram? Archived data is kept — you'll just need to log in with the next account.")) return;
  try {
    await api("/api/ig/logout", { method: "POST" });
    toast("Logged out");
    loadStatus();
  } catch (e) {
    toast(e.message, true);
  }
});

$("#igLoginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = e.target.querySelector("button");
  btn.disabled = true;
  try {
    const d = await api("/api/ig/login", {
      method: "POST",
      body: JSON.stringify({ username: $("#igUser").value, password: $("#igPass").value }),
    });
    $("#igPass").value = "";
    toast("Logged in as @" + d.username);
    loadStatus();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
});

$("#fbTokenForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = e.target.querySelector("button");
  btn.disabled = true;
  try {
    const d = await api("/api/fb/token", {
      method: "POST",
      body: JSON.stringify({ token: $("#fbToken").value }),
    });
    $("#fbToken").value = "";
    toast("Facebook token saved");
    loadStatus();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
});

// ---------- performance tuning panel ----------
let tuning = { values: {}, info: {} };

function tuningLabel(key, info) {
  return `<span class="tuning-label">${esc(info.label)}
    <span class="info" tabindex="0" data-tip="${esc(info.desc)} Recommended: ${esc(String(info.recommended))}">ⓘ</span>
    </span>`;
}

function renderTuning() {
  const panel = $("#tuningPanel");
  panel.innerHTML = "";
  for (const [key, info] of Object.entries(tuning.info)) {
    const raw = tuning.values[key];
    const val = info.kind === "int" ? parseInt(raw, 10) : parseFloat(Number(raw).toFixed(3));
    const row = document.createElement("div");
    row.className = "tuning-row";
    const step = info.step || (info.kind === "int" ? 1 : 0.05);
    row.innerHTML = `
      ${tuningLabel(key, info)}
      <input type="number" id="tune_${key}" value="${esc(String(val))}"
             min="${info.min}" max="${info.max}" step="${step}">
      <span class="tuning-rec">rec: ${esc(String(info.recommended))}</span>
    `;
    panel.appendChild(row);
  }
  panel.querySelectorAll("input").forEach((inp) =>
    inp.addEventListener("input", () => markTuningDirty()));
}

function markTuningDirty() {
  $("#tuningSave").disabled = false;
  $("#tuningStatus").textContent = "";
}

async function loadTuning() {
  try {
    const d = await api("/api/tuning");
    tuning = { values: d.tuning, info: d.info };
    renderTuning();
  } catch (err) {
    console.error("tuning load failed", err);
  }
}

$("#tuningSave").addEventListener("click", async () => {
  const vals = {};
  for (const key of Object.keys(tuning.info)) {
    const raw = $("#tune_" + key).value.trim();
    if (raw === "") continue;
    vals[key] = parseFloat(raw);
    if (isNaN(vals[key])) { toast(tuning.info[key].label + ": not a number", true); return; }
  }
  const btn = $("#tuningSave");
  btn.disabled = true;
  btn.textContent = "Saving…";
  try {
    const d = await api("/api/tuning", {
      method: "POST",
      body: JSON.stringify({ tuning: vals }),
    });
    tuning.values = d.tuning;
    renderTuning();
    $("#tuningStatus").textContent = "Saved — applies to the next job.";
    toast("Performance settings saved");
  } catch (err) {
    toast(err.message, true);
    btn.disabled = false;
  } finally {
    btn.textContent = "Save";
  }
});

$("#tuningReset").addEventListener("click", () => {
  for (const [key, info] of Object.entries(tuning.info)) {
    const inp = $("#tune_" + key);
    if (inp) inp.value = info.recommended;
  }
  markTuningDirty();
});

// ---------- archive + jobs ----------
$("#archiveForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = e.target.querySelector("button");
  btn.disabled = true;
  try {
    const d = await api("/api/archive", {
      method: "POST",
      body: JSON.stringify({
        platform: $("#platform").value,
        identifier: $("#identifier").value,
        amount: parseInt($("#amount").value || "0", 10),
        guest: $("#guestMode").checked,
      }),
    });
    $("#identifier").value = "";
    toast("Job started: " + d.title);
    watchJob(d.job_id);
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
});

// FB status banners are created lazily by the poll loop and would otherwise
// outlive the job that justified them (a cooldown that starts near the end of
// a run leaves a countdown counting down under a finished job)
function clearFbBanners() {
  for (const id of ["fb-cooldown-banner", "fb-throttle-banner"]) {
    const el = document.getElementById(id);
    if (el) el.remove();
  }
}

function watchJob(jid) {
  if (state.pollTimer) clearInterval(state.pollTimer);
  clearFbBanners();
  const line = $("#jobLine");
  const barWrap = $("#jobBarWrap");
  const bar = $("#jobBar");
  const tiles = $("#workerTiles");
  // Cancel button for the running job
  let cancelBtn = $("#jobCancel");
  if (!cancelBtn) {
    cancelBtn = document.createElement("button");
    cancelBtn.id = "jobCancel";
    cancelBtn.className = "danger";
    cancelBtn.textContent = "Cancel";
    cancelBtn.addEventListener("click", async () => {
      cancelBtn.disabled = true;
      cancelBtn.textContent = "Cancelling…";
      try { await api(`/api/jobs/${jid}/cancel`, { method: "POST" }); }
      catch (e) { toast(e.message, true); cancelBtn.disabled = false; cancelBtn.textContent = "Cancel"; }
    });
    line.after(cancelBtn);
  }
  cancelBtn.classList.remove("hidden");
  cancelBtn.disabled = false;
  cancelBtn.textContent = "Cancel";
  line.className = "status-line running";
  barWrap.classList.remove("hidden");
  bar.style.width = "0%";
  state.pollTimer = setInterval(async () => {
    try {
      const j = await api("/api/jobs/" + jid);
      // FB rate-limit cooldown banner: the gate parks all workers, which
      // looks like a hang — say so instead of staying silent
      const cd = j.fb_cooldown;
      let cdEl = document.getElementById("fb-cooldown-banner");
      if (cd && cd.active) {
        if (!cdEl) {
          cdEl = document.createElement("div");
          cdEl.id = "fb-cooldown-banner";
          cdEl.className = "status-line";
          cdEl.style.cssText = "color:#ffb347;font-weight:600;margin:4px 0";
          line.parentNode.insertBefore(cdEl, line);
        }
        const mm = Math.floor(cd.seconds_left / 60), ss = cd.seconds_left % 60;
        cdEl.textContent = `⏳ Facebook rate limit — cooling down ${mm}:${String(ss).padStart(2, "0")} (trip #${cd.trips}); job resumes automatically`;
      } else if (cdEl) cdEl.remove();
      // FB self-tuning pacing: show the shared request rate whenever pushback
      // has slowed it, so "the archive got slower" reads as a deliberate
      // backoff rather than a stall
      const th = j.fb_throttle;
      let thEl = document.getElementById("fb-throttle-banner");
      const slowed = th && th.delay &&
        (th.penalties > 0 || th.delay > (th.base || 0.6) * 1.2);
      if (slowed) {
        if (!thEl) {
          thEl = document.createElement("div");
          thEl.id = "fb-throttle-banner";
          thEl.className = "status-line";
          thEl.style.cssText = "color:#8fbc8f;font-weight:600;margin:4px 0";
          line.parentNode.insertBefore(thEl, line);
        }
        const extra = th.penalties
          ? ` after ${th.penalties} rate-limit response${th.penalties > 1 ? "s" : ""}`
          : "";
        thEl.textContent = `🐢 Facebook pacing: 1 request / ${th.delay}s${extra} — it speeds back up on its own`;
      } else if (thEl) thEl.remove();
      line.textContent = `${Math.round(j.progress)}% — ${j.message}`;
      bar.style.width = Math.round(j.progress) + "%";
      // live per-post tiles: one per worker currently doing something
      const act = j.activity || {};
      const keys = Object.keys(act).sort();
      // reuse existing tiles when possible to avoid flicker
      for (const child of Array.from(tiles.children)) {
        if (!keys.includes(child.dataset.w)) child.remove();
      }
      keys.forEach((w) => {
        let tile = tiles.querySelector(`[data-w="${CSS.escape(w)}"]`);
        if (!tile) {
          tile = document.createElement("div");
          tile.className = "worker-tile";
          tile.dataset.w = w;
          tile.innerHTML = '<span class="spin"></span><span class="wt-msg"></span>';
          tiles.appendChild(tile);
        }
        tile.querySelector(".wt-msg").textContent = act[w].msg;
      });
      if (j.status === "done" || j.status === "error" || j.status === "cancelled") {
        clearInterval(state.pollTimer);
        state.pollTimer = null;
        clearFbBanners();
        line.classList.toggle("error", j.status !== "done");
        line.classList.remove("running");
        tiles.innerHTML = "";
        cancelBtn.classList.add("hidden");
        if (j.status === "done") bar.style.width = "100%";
        setTimeout(() => barWrap.classList.add("hidden"), 1500);
        addJobLog(j);
        const nfail = (j.skipped || []).length
          + ((j.result && j.result.failed_posts) || []).length;
        showRerunBtn(jid, nfail, (j.result && j.result.failed_posts) || []);
        loadSources();
        if (state.currentSource) loadPosts(state.currentSource, true);
      }
    } catch (e) { /* job may be gone after restart */ }
  }, 1000);
}

function addJobLog(j) {
  const log = $("#jobLog");
  const row = document.createElement("div");
  row.className = "job-row " + j.status;
  row.textContent = `${j.title} — ${j.status === "done" ? "done" : j.message}`;
  log.prepend(row);
  while (log.children.length > 5) log.lastChild.remove();
}

function showRerunBtn(jid, nfail, failedPosts) {
  let btn = $("#jobRerun");
  if (!btn) {
    btn = document.createElement("button");
    btn.id = "jobRerun";
    btn.className = "secondary hidden";
    btn.textContent = "Rerun failed";
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      btn.textContent = "Starting…";
      try {
        const d = await api(`/api/jobs/${jid}/rerun`, { method: "POST" });
        toast(`Rerunning ${d.posts.length} post(s)`);
        watchJob(d.job_id);
      } catch (e) {
        toast(e.message, true);
        btn.disabled = false;
        btn.textContent = "Rerun failed";
      }
    });
    $("#jobLog").before(btn);
  }
  if (nfail > 0) {
    btn.classList.remove("hidden");
    btn.disabled = false;
    btn.textContent = `Rerun ${nfail} failed post${nfail === 1 ? "" : "s"}`;
    btn.title = failedPosts.length
      ? "Re-archive: " + failedPosts.slice(0, 5).join(", ")
        + (failedPosts.length > 5 ? "…" : "")
      : "Re-archive the posts that were skipped or failed";
  } else {
    btn.classList.add("hidden");
  }
}

// ---------- sources ----------
async function loadSources() {
  try {
    const d = await api("/api/sources");
    state.sources = d.sources;
    renderSources();
  } catch (e) {
    toast(e.message, true);
  }
}

// ---------- comment search (one archive at a time) ----------

let commentSearchAbort = null;

// The search runs against a single archive: each source has its own database
// file, so "who commented" is a per-archive question. The picker keeps itself
// pointed at the archive you have open, falling back to the first one.
function syncCommentScope() {
  const sel = $("#commentSearchScope");
  const keep = sel.value && state.sources.some((s) => s.id === sel.value)
    ? sel.value : null;
  const pick = keep || state.currentSource
    || (state.sources[0] ? state.sources[0].id : "");
  sel.innerHTML = "";
  state.sources.forEach((s) => {
    const o = document.createElement("option");
    o.value = s.id;
    o.textContent = (s.name || s.username || s.id)
      + (s.platform === "facebook" ? " · Facebook" : " · Instagram");
    sel.appendChild(o);
  });
  if (pick) sel.value = pick;
  const none = state.sources.length === 0;
  sel.disabled = none;
  // campaigns panel shares the same picker list
  const cs = $("#campSource");
  cs.innerHTML = "";
  state.sources.forEach((s) => {
    const o = document.createElement("option");
    o.value = s.id;
    o.textContent = (s.name || s.username || s.id);
    cs.appendChild(o);
  });
  if (pick) cs.value = pick;
  cs.disabled = none;
  $("#commentSearch").disabled = none;
  $("#commentSearch").placeholder = none
    ? "Archive something first"
    : "Search comments by poster name…";
}

async function runCommentSearch(offset = 0) {
  const q = $("#commentSearch").value.trim();
  if (!q) return;
  const by = $("#commentSearchBy").value;
  const source = $("#commentSearchScope").value;
  const box = $("#commentResults");
  box.classList.remove("hidden");
  if (!source) return;
  if (offset === 0) box.innerHTML = '<div class="empty">Searching…</div>';
  if (commentSearchAbort) commentSearchAbort.abort();
  commentSearchAbort = new AbortController();
  try {
    const d = await api(`/api/comments/search?q=${encodeURIComponent(q)}&by=${by}`
                        + `&source=${encodeURIComponent(source)}`
                        + `&offset=${offset}&limit=50`,
                        { signal: commentSearchAbort.signal });
    if (offset === 0) box.innerHTML = "";
    const head = document.createElement("div");
    head.className = "search-head";
    head.textContent = `${d.total} comment${d.total === 1 ? "" : "s"} `
      + `${by === "username" ? "from" : "matching"} "${q}" in `
      + `${d.source_name || source}`;
    if (offset === 0) box.appendChild(head);
    if (!d.comments.length && offset === 0) {
      box.innerHTML += '<div class="empty">No matches in this archive.</div>';
      return;
    }
    d.comments.forEach((c) => box.appendChild(commentResultCard(c)));
    if (offset + d.comments.length < d.total) {
      const more = document.createElement("div");
      more.className = "center";
      const btn = document.createElement("button");
      btn.textContent = "Load more";
      btn.addEventListener("click", () => { more.remove(); runCommentSearch(offset + 50); });
      more.appendChild(btn);
      box.appendChild(more);
    }
  } catch (e) {
    if (e.name !== "AbortError") toast(e.message, true);
  }
}

function commentResultCard(c) {
  const row = document.createElement("div");
  row.className = "comment result";
  const who = document.createElement("div");
  who.className = "who-line";
  const name = document.createElement("span");
  name.className = "who";
  name.textContent = c.author_name || c.author_username || "unknown";
  if (c.author_username) {
    const handle = document.createElement("a");
    handle.className = "handle";
    handle.href = c.author_url || "#";
    handle.target = "_blank";
    handle.textContent = "@" + c.author_username;
    who.appendChild(handle);
  }
  const when = document.createElement("span");
  when.className = "when";
  when.textContent = fmtDate(c.created_at);
  who.appendChild(when);

  const txt = document.createElement("div");
  txt.className = "txt";
  txt.textContent = c.text || (c.media_kind ? `[${c.media_kind}]` : "");

  const ctx = document.createElement("div");
  ctx.className = "hash";
  const a = document.createElement("a");
  a.href = "#";
  a.textContent = "on " + (c.source_name || c.source_username || c.post_id)
    + " · post " + fmtDate(c.post_taken_at);
  a.addEventListener("click", (e) => {
    e.preventDefault();
    openPost(c.post_id);
    $("#modal").scrollIntoView;
    window.scrollTo(0, 0);
  });
  ctx.appendChild(a);

  row.append(who, txt, ctx);
  return row;
}

$("#commentSearchForm").addEventListener("submit", (e) => {
  e.preventDefault();
  runCommentSearch(0);
});
// switching archive invalidates the results on screen
$("#commentSearchScope").addEventListener("change", () => {
  $("#commentResults").classList.add("hidden");
  $("#commentResults").innerHTML = "";
  if ($("#commentSearch").value.trim().length >= 2) runCommentSearch(0);
});
let searchDebounce = null;
$("#commentSearch").addEventListener("input", () => {
  clearTimeout(searchDebounce);
  searchDebounce = setTimeout(() => {
    if ($("#commentSearch").value.trim().length >= 2) runCommentSearch(0);
  }, 400);
});

function renderSources() {
  // keep the comment-search picker in step with the archive list
  syncCommentScope();
  const list = $("#sourceList");
  list.innerHTML = "";
  if (!state.sources.length) {
    list.innerHTML = '<div class="empty">Nothing archived yet — pick a page above.</div>';
    return;
  }
  state.sources.forEach((s) => {
    const card = document.createElement("div");
    card.className = "source";
    card.dataset.id = s.id;

    const avatar = document.createElement("img");
    avatar.className = "avatar";
    avatar.alt = "";
    avatar.src = mediaSrc(s.profile_pic_path) ||
      (s.platform === "instagram"
        ? "https://www.gravatar.com/avatar/00000000000000000000000000000000?d=mp&f=y"
        : "https://www.gravatar.com/avatar/00000000000000000000000000000000?d=mp&f=y");
    avatar.onerror = () => { avatar.style.visibility = "hidden"; };

    const info = document.createElement("div");
    info.className = "info";
    const name = document.createElement("div");
    name.className = "name";
    name.textContent = s.name || s.id;
    const sub = document.createElement("div");
    sub.className = "sub";
    sub.textContent = (s.platform === "instagram" ? "@" + (s.username || "") : "page " + s.username)
      + " · refreshed " + fmtDate(s.last_refreshed);
    info.append(name, sub);

    const stats = document.createElement("div");
    stats.className = "stats";
    stats.textContent = `${s.post_count} posts · ${s.comment_count} comments`;
    stats.title = "Archived " + fmtDate(s.created_at);

    const actions = document.createElement("div");
    actions.className = "actions";

    const btnView = document.createElement("button");
    btnView.className = "secondary";
    btnView.textContent = "View";
    btnView.addEventListener("click", (e) => { e.stopPropagation(); openSource(s.id); });

    const btnRefresh = document.createElement("button");
    btnRefresh.className = "secondary";
    btnRefresh.textContent = "Refresh";
    btnRefresh.title = "Fetch new posts + any new comments on old posts";
    btnRefresh.addEventListener("click", (e) => {
      e.stopPropagation();
      refreshSource(s.id);
    });

    // Facebook only: refresh can never re-fetch a post that was archived
    // without media (it only hands the media step the newest posts), so those
    // posts need an explicit walking pass. Hidden on Instagram, which has no
    // equivalent gap.
    if (s.platform === "facebook") {
      const btnMedia = document.createElement("button");
      btnMedia.className = "secondary";
      btnMedia.textContent = "Repair media";
      btnMedia.title = "Re-fetch media for archived posts that have none";
      btnMedia.addEventListener("click", (e) => {
        e.stopPropagation();
        repairMedia(s.id);
      });
      actions.append(btnMedia);
    }

    // Tag posts: offline analysis (Tier 0 hashtags + model topics when the
    // model is downloaded). All platforms — every archive has captions.
    const btnAnalyze = document.createElement("button");
    btnAnalyze.className = "secondary";
    btnAnalyze.textContent = "Analyze";
    btnAnalyze.title = "Offline analysis: tag posts, cluster topics, scan comments for bot campaigns";
    btnAnalyze.addEventListener("click", (e) => {
      e.stopPropagation();
      analyzeSource(s.id);
    });

    const btnDel = document.createElement("button");
    btnDel.className = "danger";
    btnDel.textContent = "×";
    btnDel.title = "Remove from archive index (files stay on disk)";
    btnDel.addEventListener("click", (e) => {
      e.stopPropagation();
      deleteSource(s.id);
    });

    actions.append(btnView, btnRefresh, btnAnalyze, btnDel);
    card.append(avatar, info, stats, actions);
    card.addEventListener("click", () => openSource(s.id));
    list.appendChild(card);
  });
}

async function refreshSource(sourceId) {
  try {
    const d = await api("/api/refresh", {
      method: "POST",
      body: JSON.stringify({ source_id: sourceId }),
    });
    toast("Refresh started");
    watchJob(d.job_id);
  } catch (e) {
    toast(e.message, true);
  }
}

async function analyzeSource(sourceId) {
  if (!confirm(
    "Run offline analysis on this archive?\n\n" +
    "Tags: hashtags/mentions now; topic clusters after the model is " +
    "downloaded (Settings → Analysis models).\n" +
    "Campaigns: scan comments for bot rings + author signals.\n\n" +
    "CPU-only, no requests — safe to run alongside archiving.",
  )) return;
  try {
    const d = await api(`/api/sources/${encodeURIComponent(sourceId)}/analyze`, {
      method: "POST",
      body: JSON.stringify({ what: "all" }),
    });
    toast("Analysis started");
    watchJob(d.job_id);
  } catch (e) {
    toast(e.message, true);
  }
}

async function repairMedia(sourceId) {
  if (!confirm(
    "Re-fetch media for every archived post that has none?\n\n" +
    "This walks the page feed far enough back to reach them, and is safe to " +
    "re-run: posts that already hold their media are left alone."
  )) return;
  try {
    const d = await api(`/api/sources/${encodeURIComponent(sourceId)}/repair-media`, {
      method: "POST",
      body: JSON.stringify({}),
    });
    toast("Media repair started");
    watchJob(d.job_id);
  } catch (e) {
    toast(e.message, true);
  }
}

async function deleteSource(sourceId) {
  if (!confirm("Remove this source (and its posts/comments) from the archive index?\nMedia files on disk are kept.")) return;
  try {
    await api("/api/sources/" + encodeURIComponent(sourceId), { method: "DELETE" });
    if (state.currentSource === sourceId) {
      state.currentSource = null;
      $("#posts").classList.add("hidden");
    }
    loadSources();
  } catch (e) {
    toast(e.message, true);
  }
}

// ---------- posts ----------
function openSource(sourceId) {
  state.currentSource = sourceId;
  syncCommentScope();  // search this archive, not whichever was picked before
  state.postsOffset = 0;
  state.tagFilter = "";
  state.selectedPosts.clear();
  state.selectionActive = false;
  const s = state.sources.find((x) => x.id === sourceId);
  $("#postsTitle").textContent = (s ? s.name + " — " : "") + "Posts";
  $("#tagFilter").value = "";
  $("#topicFilter").value = "";
  $("#sortOrder").value = "newest";
  $("#dateMode").value = "all";
  $("#dateA").value = "";
  $("#dateB").value = "";
  syncDateVisibility();
  $("#selToggle").checked = true;
  updateSelectionUi();
  $("#posts").classList.remove("hidden");
  loadTagFilter(sourceId);
  loadTopicFilter(sourceId);
  loadPosts(sourceId, true);
}

async function loadTagFilter(sourceId) {
  const sel = $("#tagFilter");
  try {
    const d = await api("/api/tags?source=" + encodeURIComponent(sourceId));
    const current = state.tagFilter || "";
    sel.innerHTML = '<option value="">All tags</option>';
    (d.tags || []).forEach((t) => {
      const opt = document.createElement("option");
      opt.value = t.username.toLowerCase();
      opt.textContent = `${t.name || "@" + t.username} (${t.count})`;
      sel.appendChild(opt);
    });
    sel.value = current;
    // the previously selected tag vanished (no posts carry it anymore)
    if (sel.value !== current) {
      sel.value = "";
      state.tagFilter = "";
    }
  } catch (e) { /* tags are optional sugar; leave the dropdown as-is */ }
}

async function loadPosts(sourceId, reset) {
  if (reset) {
    state.postsOffset = 0;
    $("#postGrid").innerHTML = "";
  }
  try {
    const tag = state.tagFilter ? "&tag=" + encodeURIComponent(state.tagFilter) : "";
    const topic = state.topicFilter ? "&topic=" + encodeURIComponent(state.topicFilter) : "";
    const sort = "&sort=" + encodeURIComponent($("#sortOrder").value || "newest");
    const dates = dateParams();
    const ds = dates.toString() ? "&" + dates.toString() : "";
    const d = await api(`/api/posts?source=${encodeURIComponent(sourceId)}&offset=${state.postsOffset}${tag}${topic}${sort}${ds}`);
    renderPosts(d.posts);
    state.postsOffset += d.posts.length;
    $("#loadMoreWrap").classList.toggle("hidden", state.postsOffset >= d.total);
    let label = `${d.total} post${d.total === 1 ? "" : "s"}`;
    if (state.tagFilter) label += " with this tag";
    if (state.topicFilter) label += " in this topic";
    if (dates.toString()) label += " in range";
    $("#postCount").textContent = label;
  } catch (e) {
    toast(e.message, true);
  }
}

async function loadTopicFilter(sourceId) {
  const sel = $("#topicFilter");
  try {
    const d = await api("/api/sources/" + encodeURIComponent(sourceId) + "/topics");
    const current = state.topicFilter || "";
    sel.innerHTML = '<option value="">All topics</option>';
    (d.topics || []).forEach((t) => {
      const opt = document.createElement("option");
      opt.value = t.tag;
      opt.textContent = `${t.label || t.tag} (${t.n ?? t.count ?? 0})`;
      opt.title = t.tag;
      sel.appendChild(opt);
    });
    sel.value = current;
    if (sel.value !== current) {
      sel.value = "";
      state.topicFilter = "";
    }
    sel.classList.toggle("hidden", !(d.topics || []).length);
  } catch (e) { sel.classList.add("hidden"); }
}

$("#topicFilter").addEventListener("change", () => {
  state.topicFilter = $("#topicFilter").value;
  if (state.currentSource) loadPosts(state.currentSource, true);
});

$("#tagFilter").addEventListener("change", () => {
  state.tagFilter = $("#tagFilter").value;
  if (state.currentSource) loadPosts(state.currentSource, true);
});
$("#sortOrder").addEventListener("change", () => {
  if (state.currentSource) loadPosts(state.currentSource, true);
});
["#dateMode", "#dateA", "#dateB"].forEach((sel) => {
  $(sel).addEventListener("change", () => {
    syncDateVisibility();
    if (state.currentSource) loadPosts(state.currentSource, true);
  });
});
$("#dateClear").addEventListener("click", () => {
  $("#dateMode").value = "all";
  $("#dateA").value = "";
  $("#dateB").value = "";
  syncDateVisibility();
  if (state.currentSource) loadPosts(state.currentSource, true);
});

// ---------- selection + per-post refresh ----------
function updateSelectionUi() {
  const n = state.selectedPosts.size;
  const btn = $("#refreshSelected");
  btn.classList.toggle("hidden", n === 0);
  btn.textContent = n ? `Refresh selected (${n})` : "Refresh selected";
}

function applySelectAll() {
  // Check (or uncheck) every rendered card to match the All toggle.
  const want = $("#selToggle").checked;
  document.querySelectorAll("#postGrid .post-card").forEach((card) => {
    const cb = card.querySelector(".sel");
    if (!cb) return;
    cb.checked = want;
    const id = card.dataset.id;
    if (want) state.selectedPosts.add(id);
    else state.selectedPosts.delete(id);
  });
  updateSelectionUi();
}

$("#selToggle").addEventListener("change", () => {
  applySelectAll();
});

$("#refreshSelected").addEventListener("click", async () => {
  const ids = [...state.selectedPosts];
  if (!ids.length) return;
  if (!confirm(`Refresh ${ids.length} selected post(s) now?`)) return;
  try {
    const d = await api("/api/refresh", {
      method: "POST",
      body: JSON.stringify({ source_id: state.currentSource, only: ids }),
    });
    toast("Job started: " + d.title);
    watchJob(d.job_id);
  } catch (e) {
    toast(e.message, true);
  }
});

async function refreshOnePost(postId) {
  try {
    const d = await api(`/api/posts/${encodeURIComponent(postId)}/refresh`, { method: "POST" });
    toast("Job started: " + d.title);
    watchJob(d.job_id);
  } catch (e) {
    toast(e.message, true);
  }
}

function renderPosts(posts) {
  const grid = $("#postGrid");
  if (!posts.length && state.postsOffset === 0) {
    grid.innerHTML = '<div class="empty">No posts archived.</div>';
    return;
  }
  posts.forEach((p) => {
    const card = document.createElement("div");
    card.className = "post-card";
    card.dataset.id = p.id;

    const thumb = document.createElement("img");
    thumb.className = "thumb";
    thumb.loading = "lazy";
    const src = mediaSrc(p.thumb_path);
    if (src) {
      thumb.src = src;
      thumb.onerror = () => {
        // local file missing/broken — fall back to the CDN URL, then hide
        if (p.thumb_url && thumb.dataset.fellback !== "1") {
          thumb.dataset.fellback = "1";
          thumb.src = p.thumb_url;
        } else {
          thumb.style.visibility = "hidden";
        }
      };
    } else if (p.thumb_url) {
      thumb.src = p.thumb_url;
      thumb.onerror = () => { thumb.style.visibility = "hidden"; };
    } else {
      thumb.style.visibility = "hidden";
    }
    if (p.thumb_kind === "video") {
      const badge = document.createElement("span");
      badge.className = "vid-badge";
      badge.textContent = "▶";
      card.appendChild(badge);
    }

    const meta = document.createElement("div");
    meta.className = "meta";
    const cap = document.createElement("div");
    cap.className = "cap";
    cap.textContent = p.caption || "(no caption)";
    const counts = document.createElement("div");
    counts.className = "counts";
    counts.innerHTML =
      `❤ ${fmtCount(p.like_count)} · 💬 ${fmtCount(p.comment_count)} · ` +
      `↗ ${fmtCount(p.share_count)} · ${esc(p.media_type || "")} · ${esc(fmtDate(p.taken_at))}`;
    meta.append(cap, counts);

    card.append(thumb, meta);

    // per-post controls: selection checkbox + single-post refresh button
    const tools = document.createElement("div");
    tools.className = "post-tools";
    const sel = document.createElement("input");
    sel.type = "checkbox";
    sel.className = "sel";
    sel.title = "Include this post in 'Refresh selected'";
    sel.checked = state.selectedPosts.has(p.id);
    sel.addEventListener("click", (e) => e.stopPropagation());
    sel.addEventListener("change", () => {
      if (sel.checked) state.selectedPosts.add(p.id);
      else state.selectedPosts.delete(p.id);
      updateSelectionUi();
    });
    const btnRef = document.createElement("button");
    btnRef.className = "mini-refresh";
    btnRef.textContent = "⟳";
    btnRef.title = "Refresh this post (counts, media, comments)";
    btnRef.addEventListener("click", (e) => {
      e.stopPropagation();
      refreshOnePost(p.id);
    });
    tools.append(sel, btnRef);
    card.appendChild(tools);

    card.style.position = "relative";
    card.addEventListener("click", () => openPost(p.id));
    grid.appendChild(card);
  });
  // If select-all is active, newly loaded pages get checked too.
  if ($("#selToggle").checked) applySelectAll();
}

$("#loadMore").addEventListener("click", () => {
  if (state.currentSource) loadPosts(state.currentSource, false);
});

// ---------- post detail ----------
async function openPost(postId) {
  try {
    const d = await api("/api/posts/" + encodeURIComponent(postId));
    renderModal(d);
    $("#modal").classList.remove("hidden");
  } catch (e) {
    toast(e.message, true);
  }
}

function renderModal(d) {
  renderModalContent(d);
}

function renderModalContent(d) {
  const p = d.post;
  const box = $("#modalContent");
  box.innerHTML = "";

  const head = document.createElement("div");
  head.className = "post-head";
  const who = document.createElement("span");
  who.className = "who";
  who.textContent = p.source_name || p.source_id;
  const when = document.createElement("span");
  when.className = "when";
  when.textContent = fmtDate(p.taken_at) + " · archived " + fmtDate(p.first_archived_at);
  const link = document.createElement("a");
  link.className = "permalink";
  link.href = p.permalink || "#";
  link.target = "_blank";
  link.textContent = "source ↗";
  head.append(who, when, link);

  const strip = document.createElement("div");
  strip.className = "media-strip";
  d.media.forEach((m) => {
    if (m.kind === "video") {
      const v = document.createElement("video");
      v.controls = true;
      v.preload = "metadata";
      const poster = mediaSrc(m.poster_path);
      if (poster) v.poster = poster;
      const src = mediaSrc(m.local_path);
      if (src) v.src = src;
      else if (m.source_url) v.src = m.source_url;
      strip.appendChild(v);
    } else {
      const img = document.createElement("img");
      const src = mediaSrc(m.local_path);
      if (src) {
        img.src = src;
        img.onerror = () => {
          if (m.source_url && img.dataset.fellback !== "1") {
            img.dataset.fellback = "1";
            img.src = m.source_url;
          }
        };
      } else if (m.source_url) img.src = m.source_url;
      img.alt = "";
      strip.appendChild(img);
    }
  });
  if (!d.media.length) strip.classList.add("hidden");

  const caption = document.createElement("div");
  caption.className = "post-caption";
  caption.textContent = p.caption || "";

  const metaGrid = document.createElement("div");
  metaGrid.className = "meta-grid";
  const cells = [
    ["Likes", fmtCount(p.like_count)],
    ["Comments", fmtCount(p.comment_count)],
    ["Shares", fmtCount(p.share_count)],
    ["Views", fmtCount(p.view_count)],
    ["Posted", fmtDate(p.taken_at)],
    ["Archived", fmtDate(p.first_archived_at)],
  ];
  if (p.reactions && p.reactions.total != null) {
    cells.push(["Reactions", fmtCount(p.reactions.total)]);
  }
  cells.forEach(([k, v]) => {
    const c = document.createElement("div");
    c.className = "meta-cell";
    c.innerHTML = `<div class="k">${esc(k)}</div><div class="v">${esc(v)}</div>`;
    metaGrid.appendChild(c);
  });

  const tags = document.createElement("div");
  tags.className = "tags";
  (p.tags || []).forEach((t) => {
    const pill = document.createElement("span");
    pill.className = "tag-pill";
    pill.textContent = (t.type === "mention" ? "@" : "") + (t.name || t.username || t.id || "");
    if (t.username) pill.title = "@" + t.username;
    tags.appendChild(pill);
  });
  if (!tags.children.length) tags.classList.add("hidden");

  // content tags from offline analysis (hashtags/mentions/topics) — a
  // separate pill row, visually and semantically distinct from tagged accounts
  const ct = (d.content_tags || []);
  let ctRow = null;
  if (ct.length) {
    ctRow = document.createElement("div");
    ctRow.className = "tags content-tags";
    ct.forEach((t) => {
      const pill = document.createElement("span");
      pill.className = "tag-pill topic-pill";
      const prefix = t.kind === "mention" ? "@" : t.kind === "hashtag" ? "#" : "◈ ";
      pill.textContent = prefix + (t.label || t.tag);
      if (t.kind === "topic") {
        pill.title = "Topic cluster" + (t.score != null ? ` (match ${(t.score * 100).toFixed(0)}%)` : "")
          + " — click to browse this topic";
        pill.style.cursor = "pointer";
        pill.addEventListener("click", () => {
          $("#modal").classList.add("hidden");
          state.topicFilter = t.tag;
          $("#topicFilter").value = t.tag;
          loadPosts(state.currentSource, true);
        });
      } else {
        pill.title = t.kind + " (extracted from caption)";
      }      ctRow.appendChild(pill);
    });
  }


  // media integrity: source URL + content hash per file
  const integrity = document.createElement("details");
  integrity.className = "integrity";
  const sum = document.createElement("summary");
  sum.textContent = "Source URLs & content hashes (" + d.media.length + " file(s))";
  integrity.appendChild(sum);
  d.media.forEach((m) => {
    const row = document.createElement("div");
    row.className = "comment";
    const line = document.createElement("div");
    line.className = "txt";
    const sha = m.sha256 ? m.sha256 : "not downloaded";
    line.textContent = `#${m.position + 1} [${m.kind}] sha256 ${sha}`;
    const url = document.createElement("div");
    url.className = "hash";
    url.textContent = m.source_url || "(no source URL)";
    if (m.local_path) url.textContent += " → " + m.local_path;
    row.append(line, url);
    integrity.appendChild(row);
  });
  integrity.open = false;

  const comments = document.createElement("div");
  comments.className = "comments";
  const h3 = document.createElement("h3");
  h3.textContent = `Comments (${d.comments.length})`;
  // comment date filter + sort, applied server-side via refetch
  const ctools = document.createElement("span");
  ctools.className = "comment-tools";
  const cdateMode = document.createElement("select");
  cdateMode.className = "comment-date-mode";
  cdateMode.title = "Filter comments by date posted";
  cdateMode.innerHTML = '<option value="all">All dates</option>'
    + '<option value="after">After…</option>'
    + '<option value="before">Before…</option>'
    + '<option value="between">Between…</option>'
    + '<option value="on">On…</option>';
  const cdateA = document.createElement("input");
  cdateA.type = "date";
  cdateA.className = "comment-date hidden";
  const csep = document.createElement("span");
  csep.className = "hidden";
  csep.textContent = "–";
  const cdateB = document.createElement("input");
  cdateB.type = "date";
  cdateB.className = "comment-date hidden";
  ctools.append(cdateMode, cdateA, csep, cdateB);
  cdateMode.addEventListener("change", () => {
    const m = cdateMode.value;
    cdateA.classList.toggle("hidden", m === "all");
    cdateB.classList.toggle("hidden", m !== "between");
    csep.classList.toggle("hidden", m !== "between");
    refetchComments();
  });
  [cdateA, cdateB].forEach((el) => el.addEventListener("change", refetchComments));
  async function refetchComments() {
    const p = new URLSearchParams();
    const m = cdateMode.value, a = cdateA.value, b = cdateB.value;
    if (m === "on" && a) p.set("con", a);
    else if (m === "after" && a) p.set("cafter", a);
    else if (m === "before" && a) p.set("cbefore", a);
    else if (m === "between") { if (a) p.set("cafter", a); if (b) p.set("cbefore", b); }
    try {
      const dd = await api("/api/posts/" + encodeURIComponent(d.post.id) + (p.toString() ? "?" + p.toString() : ""));
      renderModalContent(dd);  // re-render modal with filtered comments
    } catch (e) { toast(e.message, true); }
  }
  const csort = document.createElement("select");
  csort.className = "comment-sort";
  csort.title = "Sort comments by time posted";
  csort.innerHTML = '<option value="oldest">Oldest first</option>'
    + '<option value="newest">Newest first</option>';
  csort.value = state.commentSort;
  csort.addEventListener("change", () => {
    state.commentSort = csort.value;
    renderModalContent(d);   // re-render in place, keeps the modal open
  });
  const h3wrap = document.createElement("span");
  h3wrap.className = "comments-head";
  h3wrap.append(h3, csort, ctools);
  comments.appendChild(h3wrap);
  // comment sort: oldest-first (default) or newest-first, top-level + replies
  const commentDir = state.commentSort === "newest" ? -1 : 1;
  const byTime = (a, b) => commentDir * (new Date(a.created_at || 0) - new Date(b.created_at || 0));
  const byExternal = new Map();
  d.comments.forEach((c) => byExternal.set(c.external_id, c));
  const byParent = new Map();
  d.comments.forEach((c) => {
    const key = c.parent_external_id || "root";
    if (!byParent.has(key)) byParent.set(key, []);
    byParent.get(key).push(c);
  });
  const renderThread = (root) => {
    const stack = [...(byParent.get("root") || [])].sort(byTime);
    while (stack.length) {
      const c = stack.shift();
      const div = document.createElement("div");
      div.className = "comment" + (c.parent_external_id ? " reply" : "");
      const who = document.createElement("span");
      who.className = "who";
      who.textContent = c.author_name || c.author_username || "?";
      // bot/campaign flag: red pill next to the name. "Potential Campaign"
      // when the comment sits in a cross-author duplicate ring; "Potential
      // Bot" when the author's own behaviour (dup_ratio) is suspicious.
      const flag = (d.bot_flags || {})[c.id]
        || (((d.flagged_authors || []).includes(c.author_id)) ? "bot" : null);
      if (flag) {
        const pill = document.createElement("span");
        pill.className = "bot-pill";
        pill.textContent = flag === "campaign" ? "Potential Campaign" : "Potential Bot";
        pill.title = "Flagged by offline analysis — review before trusting";
        div.appendChild(pill);
      }
      // flagged authors are clickable: show their entire comment history in
      // this archive so you can verify "100+ comments, 2 unique texts" by eye
      if (flag && c.author_id) {
        who.classList.add("flagged-author");
        who.title = "View all comments from this account in this archive";
        who.style.cursor = "pointer";
        who.addEventListener("click", () => showAuthorHistory(c.author_id, c.author_name || c.author_username || c.author_id, d.post.source_id));
      }
      if (c.author_username) {
        const handle = document.createElement("a");
        handle.className = "handle";
        handle.textContent = "@" + c.author_username;
        handle.href = c.author_url || ("https://www.instagram.com/" + c.author_username + "/");
        handle.target = "_blank";
        div.append(who, handle);
      } else {
        div.appendChild(who);
      }
      const when = document.createElement("span");
      when.className = "when";
      when.textContent = fmtDate(c.created_at) + " · archived " + fmtDate(c.first_archived_at);
      div.appendChild(when);
      const txt = document.createElement("div");
      txt.className = "txt";
      txt.textContent = c.text || "";
      div.appendChild(txt);
      // GIF / sticker / image comment attachments
      if (c.media_kind && (c.media_path || c.media_url)) {
        const msrc = mediaSrc(c.media_path) || c.media_url;
        if (c.media_kind === "gif" || /\.(mp4|webm)(\?|$)/.test(msrc)) {
          const gif = document.createElement("video");
          gif.className = "comment-media";
          gif.src = msrc;
          gif.autoplay = true; gif.muted = true; gif.loop = true;
          gif.playsInline = true;
          div.appendChild(gif);
        } else {
          const img = document.createElement("img");
          img.className = "comment-media";
          img.src = msrc;
          img.loading = "lazy";
          div.appendChild(img);
        }
      }
      comments.appendChild(div);
      const kids = byParent.get(c.external_id) || [];
      kids.sort(byTime);
      stack.unshift(...kids);
    }
  };
  renderThread();

  box.append(head, strip, caption, metaGrid, tags);
  if (ctRow) box.appendChild(ctRow);   // derived pills after tagged accounts
  box.append(integrity, comments);
}

// ---------- campaigns panel ----------
let campTab = "clusters";

function openCampaignsPanel() {
  $("#campaigns").classList.remove("hidden");
  $("#campaigns").scrollIntoView({ behavior: "smooth" });
  syncCommentScope();  // keeps #campSource in sync too
  loadCampaignTab();
}

$("#openCampaigns").addEventListener("click", openCampaignsPanel);
[["#campTabClusters", "clusters"], ["#campTabAccounts", "accounts"],
 ["#campTabFlagged", "flagged"]].forEach(([id, t]) => {
  $(id).addEventListener("click", () => { campTab = t; loadCampaignTab(); });
});
$("#campSource").addEventListener("change", loadCampaignTab);
$("#campMinComments").addEventListener("change", () => {
  if (campTab === "accounts") loadCampaignTab();
});

function loadCampaignTab() {
  const body = $("#campBody");
  body.innerHTML = "<div class='status-line'>Loading…</div>";
  const src = $("#campSource").value;
  if (!src) { body.innerHTML = "<div class='status-line'>Archive something first.</div>"; return; }
  const sid = encodeURIComponent(src);
  if (campTab === "clusters") {
    api(`/api/sources/${sid}/clusters?limit=100`).then(renderClusters).catch(e => {
      body.innerHTML = ""; toast(e.message, true);
    });
  } else if (campTab === "accounts") {
    const mc = $("#campMinComments").value || 5;
    api(`/api/sources/${sid}/authors?min_comments=${mc}&sort=dup_ratio`).then(renderAuthors)
      .catch(e => { body.innerHTML = ""; toast(e.message, true); });
  } else {
    // flagged comments: the dedicated archive-wide endpoint, newest first
    api(`/api/sources/${sid}/flagged-comments?limit=200`).then((d) => {
      body.innerHTML = "";
      const list = document.createElement("div");
      list.className = "flagged-list";
      (d.comments || []).forEach((m) => list.appendChild(flaggedRow(m)));
      if (!list.children.length) {
        body.innerHTML = "<div class='status-line'>No flagged comments — run Analyze first.</div>";
      } else {
        const cap = document.createElement("div");
        cap.className = "status-line";
        cap.textContent = `${d.total} flagged comment(s) archive-wide`;
        body.append(cap, list);
      }
    }).catch(e => { body.innerHTML = ""; toast(e.message, true); });
  }
}

function flaggedRow(m) {
  const div = document.createElement("div");
  div.className = "comment flagged-comment";
  const who = document.createElement("span");
  who.className = "who";
  who.textContent = m.author_name || m.author_username || m.author_id || "?";
  const pill = document.createElement("span");
  pill.className = "bot-pill";
  pill.textContent = "Potential Campaign";
  const when = document.createElement("span");
  when.className = "when";
  when.textContent = fmtDate(m.created_at);
  const txt = document.createElement("div");
  txt.className = "txt";
  txt.textContent = m.text || "";
  div.append(who, pill, when, txt);
  return div;
}

function renderClusters(d) {
  const body = $("#campBody");
  body.innerHTML = "";
  const cls = d.clusters || [];
  if (!cls.length) {
    body.innerHTML = "<div class='status-line'>No duplicate clusters found — run Analyze first.</div>";
    return;
  }
  cls.forEach((c) => {
    const div = document.createElement("div");
    div.className = "cluster-card";
    const head = document.createElement("div");
    head.className = "cluster-head";
    head.innerHTML = `<b>${esc(c.author_count)}</b> account(s) · <b>${esc(c.comment_count)}</b> comment(s)`
      + ` <span class='cluster-kind'>[${esc(c.kind)}]</span>`;
    const rep = document.createElement("div");
    rep.className = "txt";
    rep.textContent = "“" + (c.representative || "") + "”";
    const members = document.createElement("details");
    const sum = document.createElement("summary");
    sum.textContent = `${(c.members || []).length} member comment(s)`;
    members.appendChild(sum);
    (c.members || []).forEach((m) => {
      const row = document.createElement("div");
      row.className = "comment";
      const who = document.createElement("span");
      who.className = "who";
      who.textContent = m.author_name || m.author_username || m.author_id || "?";
      const txt = document.createElement("div");
      txt.className = "txt";
      txt.textContent = m.text || "";
      row.append(who, txt);
      members.appendChild(row);
    });
    div.append(head, rep, members);
    body.appendChild(div);
  });
}

function renderAuthors(d) {
  const body = $("#campBody");
  body.innerHTML = "";
  const authors = d.authors || [];
  if (!authors.length) {
    body.innerHTML = "<div class='status-line'>No author signals — run Analyze first.</div>";
    return;
  }
  const table = document.createElement("table");
  table.className = "author-table";
  table.innerHTML = "<thead><tr><th>Author</th><th>Comments</th><th>Posts</th>"
    + "<th>Distinct texts</th><th>Dup ratio</th><th>Max repeats</th></tr></thead>";
  const tb = document.createElement("tbody");
  authors.forEach((a) => {
    const tr = document.createElement("tr");
    const suspicious = (a.dup_ratio || 0) >= 0.5 && a.comments >= 5;
    if (suspicious) tr.className = "suspicious";
    const name = a.author_name || a.author_username || a.author_id;
    const tdName = document.createElement("td");
    tdName.textContent = name;
    tdName.className = "clickable";
    tdName.title = "View all comments from this account";
    tdName.addEventListener("click", () => showAuthorHistory(a.author_id, name, $("#campSource").value));
    const cells = [a.comments, a.distinct_posts, a.distinct_texts,
                   (a.dup_ratio != null ? a.dup_ratio.toFixed(2) : "—"), a.max_text_repeats];
    tr.appendChild(tdName);
    cells.forEach((v) => {
      const td = document.createElement("td");
      td.textContent = v;
      tr.appendChild(td);
    });
    tb.appendChild(tr);
  });
  table.appendChild(tb);
  body.appendChild(table);
}

async function showAuthorHistory(authorId, name, srcOverride) {
  // explicit source wins (post modal knows which archive it came from);
  // fall back to the campaigns picker, then the comment-search scope
  const src = srcOverride || $("#campSource").value || $("#commentSearchScope").value;
  if (!src) return;
  const d = await api(`/api/comments/search?source=${encodeURIComponent(src)}`
    + `&author_id=${encodeURIComponent(authorId)}&limit=200`);
  const box = $("#modalContent");
  box.innerHTML = "";
  const h2 = document.createElement("h2");
  h2.textContent = `Comments from ${name} (${d.total})`;
  box.appendChild(h2);
  const list = document.createElement("div");
  list.className = "comments";
  (d.comments || []).forEach((c) => {
    const div = document.createElement("div");
    div.className = "comment";
    const when = document.createElement("span");
    when.className = "when";
    when.textContent = fmtDate(c.created_at);
    const txt = document.createElement("div");
    txt.className = "txt";
    txt.textContent = c.text || "";
    div.append(when, txt);
    list.appendChild(div);
  });
  box.appendChild(list);
  $("#modal").classList.remove("hidden");
}

// ---------- modal close ----------
document.querySelectorAll("[data-close]").forEach((el) => {
  el.addEventListener("click", () => $("#modal").classList.add("hidden"));
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") $("#modal").classList.add("hidden");
});

// ---------- boot ----------
loadStatus();
loadSources();
loadTuning();