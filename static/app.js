/* Playlist Overviewer - front end (vanilla JS, no build step) */
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

let state = {
  overview: null,
  sources: null,
  config: null,
  detail: null,        // currently open link result
  spotifyPlaylists: null, // cached list from GET /api/spotify/playlists
  spotifyError: "",
  spotifyLoading: false,
  sort: { key: "missing", dir: "desc" },
  spotifyFolders: null, // { ok, tree, pinned, error, summary } from /api/spotify/folders
  tree: null,            // open folders in the Spotify playlist picker: id -> true
  treeSelected: "",
  ttree: null,           // open folders in the Traktor playlist picker: "DnB / HQ" -> true
  traktorSelected: "",   // display path of the picked Traktor playlist
};

/* sort options for the overview; own = saved order (config.order) */
const SORTS = {
  missing:     { label: "Missing tracks",  def: "desc", get: l => l.missing },
  missing_pct: { label: "Missing %",       def: "desc", get: l => l.missing_pct },
  coverage:    { label: "Coverage %",      def: "asc",  get: l => l.coverage },
  extra:       { label: "Extra in Traktor", def: "desc", get: l => l.extra_count },
  total:       { label: "Spotify tracks",  def: "desc", get: l => l.total },
  matched:     { label: "In Traktor",      def: "desc", get: l => l.matched },
  name:        { label: "Name (A–Z)",      def: "asc",  get: l => (l.name || "").toLowerCase() },
  own:         { label: "Own order",       def: "asc",  get: null },
};

/* ------------------------------------------------------------------ */
/* helpers */
/* ------------------------------------------------------------------ */

function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

async function api(path, opts) {
  const res = await fetch(path, Object.assign({ headers: { "Content-Type": "application/json" } }, opts || {}));
  let data = null;
  try { data = await res.json(); } catch (e) { /* ignore */ }
  if (!res.ok) {
    const msg = (data && data.error) || ("HTTP " + res.status);
    throw new Error(msg);
  }
  return data;
}

let toastTimer = null;
function toast(msg, isError) {
  const el = $("#toast");
  el.textContent = msg;
  el.className = "toast" + (isError ? " err" : "");
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 3600);
}

function shortPath(p, maxLen = 46) {
  if (!p) return "";
  const n = p.replace(/\\/g, "/");
  if (n.length <= maxLen) return n;
  return "…" + n.slice(-(maxLen - 1));
}

function pct(n, digits = 1) {
  return (Math.round(n * Math.pow(10, digits)) / Math.pow(10, digits)).toFixed(digits) + "%";
}

function scoreClass(score) {
  if (score >= 0.85) return "hi";
  if (score >= 0.75) return "mid";
  return "";
}

/* playlist id from any Spotify link / URI / bare id */
function parsePlaylistId(text) {
  text = (text || "").trim();
  let m = text.match(/spotify:playlist:([A-Za-z0-9]+)/);
  if (m) return m[1];
  m = text.match(/open\.spotify\.com\/(?:intl-[a-z-]+\/)?playlist\/([A-Za-z0-9]+)/);
  if (m) return m[1];
  if (/^[A-Za-z0-9]{10,40}$/.test(text)) return text;
  return "";
}

/* ------------------------------------------------------------------ */
/* overview rendering */
/* ------------------------------------------------------------------ */

function renderSummary(ov) {
  const s = ov.summary;
  const missingLinks = ov.links.filter(l => l.missing > 0).length;
  const withTracks = ov.links.filter(l => l.total > 0);
  const best = withTracks.slice().sort((a, b) => b.coverage - a.coverage || b.total - a.total)[0];
  const worst = withTracks.slice().sort((a, b) => a.coverage - b.coverage || b.missing - a.missing)[0];
  $("#summary").innerHTML = `
    <div class="stat accent">
      <div class="k">Linked playlists</div>
      <div class="v">${s.playlists}</div>
      <div class="sub">${missingLinks} with missing tracks</div>
    </div>
    <div class="stat ${s.missing ? "bad" : "good"}">
      <div class="k">Spotify tracks total</div>
      <div class="v">${s.tracks}</div>
      <div class="sub">${s.matched} in Traktor · ${s.missing} missing</div>
    </div>
    <div class="stat ${s.coverage >= 90 ? "good" : s.coverage >= 75 ? "" : "bad"}">
      <div class="k">Overall coverage</div>
      <div class="v">${pct(s.coverage)}</div>
      <div class="sub">of all Spotify tracks downloaded</div>
    </div>
    <div class="stat">
      <div class="k">Best / worst</div>
      <div class="v" style="font-size:17px">${best ? esc(best.name) : "—"}</div>
      <div class="sub">${best ? pct(best.coverage) + " · worst: " + esc(worst.name) + " " + pct(worst.coverage) : "link a playlist to start"}</div>
    </div>`;
}

function barHtml(l) {
  const total = l.total || 1;
  const okPct = (l.matched / total) * 100;
  const noPct = (l.missing / total) * 100;
  return `<div class="bar" title="matched ${l.matched} · missing ${l.missing}">
      <div class="seg ok" style="width:${okPct}%"></div>
      <div class="seg no" style="width:${noPct}%"></div>
    </div>`;
}

function pctColor(l) {
  if (l.coverage >= 90) return "green";
  if (l.coverage >= 75) return "amber";
  return "red";
}

function linkKey(l) {
  return (l.spotify && l.spotify.id) || "";
}

/* checked missing tracks (waiting to be run), per playlist:
   state.checked[key] = Set of spotify track ids */
function checkedSet(key) {
  if (!state.checked) state.checked = {};
  if (!state.checked[key]) state.checked[key] = new Set();
  return state.checked[key];
}
function cssEsc(v) {
  return (window.CSS && CSS.escape) ? CSS.escape(v) : String(v).replace(/["\\]/g, "\\$&");
}
function checkedCount(key) { return checkedSet(key).size; }
function jobKey(job) { return `${job && job.playlist_id || ""}|${job && job.spotify_id || ""}`; }
/* jobs still waiting/running (key -> job), so rows can show their state */
function activeJobKeys() {
  const m = new Map();
  for (const j of state.jobs || []) {
    if (j.status === "running" || j.status === "queued") m.set(jobKey(j), j);
  }
  return m;
}

/* thumbnail + title/artist row for a missing Spotify track */
function missingRow(m, openKey) {
  const sp = m.spotify || {};
  const img = sp.image || "";
  const thumb = img
    ? `<img class="miss-thumb" src="${esc(img)}" alt="" loading="lazy" onerror="this.style.visibility='hidden'">`
    : `<span class="miss-thumb ph" aria-hidden="true"></span>`;
  const runBtn = sp.spotify_id && openKey
    ? `<button class="miss-run" data-run="${esc(sp.spotify_id)}" data-run-link="${esc(openKey)}" title="${esc(commandLabel())}">▶</button>`
    : "";
  const cb = sp.spotify_id && openKey
    ? `<input type="checkbox" class="miss-check" data-check="${esc(sp.spotify_id)}" data-check-link="${esc(openKey)}" title="Select for running" ${checkedSet(openKey).has(sp.spotify_id) ? "checked" : ""}>`
    : "";
  return `<div class="miss-row" title="${esc(sp.artist || "")} – ${esc(sp.title || "")}" ${openKey ? `data-open="${esc(openKey)}"` : ""} ${sp.spotify_id && openKey ? `data-missing-id="${esc(sp.spotify_id)}" data-missing-link="${esc(openKey)}"` : ""}>
      ${cb}${thumb}
      <div class="miss-text">
        <div class="miss-title">${esc(sp.title || "")}</div>
        <div class="miss-artist">${esc(sp.artist || "")}</div>
      </div>
      <span class="miss-state" hidden></span>
      ${runBtn}
    </div>`;
}

/* tooltip for the run buttons: shows the configured command or a hint */
function commandLabel() {
  const cmd = (state.sources && state.sources.command) || "";
  return cmd ? "Run: " + cmd : "Run command for this track (configure it in Settings)";
}

/* run the active command for missing tracks, one at a time.  The server
   queues them: only one command runs, the rest wait (status "queued") and
   start in order as soon as the previous one finishes. */
async function runTrackCommand(linkKeyValue, spotifyIds, btn) {
  const cmd = (state.sources && state.sources.command) || "";
  if (!cmd) {
    toast("No command configured — set it in Settings → Missing-track command", true);
    const el = $("#set-command");
    if (el) { $("#settings").scrollIntoView({ behavior: "smooth", block: "center" }); el.focus(); }
    return;
  }
  const ids = (Array.isArray(spotifyIds) ? spotifyIds : [spotifyIds]).filter(Boolean);
  if (!ids.length) return;
  if (btn) { btn.disabled = true; btn.classList.add("running"); }
  let started = 0; let queued = 0; let firstJobId = null; let lastJob = null; let error = "";
  for (const spotifyId of ids) {
    try {
      const res = await api("/api/run", { method: "POST", body: JSON.stringify({
        playlist_id: linkKeyValue, spotify_id: spotifyId,
      }) });
      if (!res.ok) { error = res.error || "Could not run the command"; break; }
      started++;
      if (res.status === "queued") queued++;
      if (!firstJobId) firstJobId = res.job_id;
      lastJob = res;
    } catch (e) { error = e.message; break; }
  }
  if (btn && btn.isConnected) { btn.disabled = false; btn.classList.remove("running"); }
  if (error && !started) { toast(error, true); return; }
  if (started === 1 && lastJob) {
    if (lastJob.status === "queued") toast(`Queued: ${lastJob.command}`);
    else toast(`Started: ${lastJob.command}` + (lastJob.cwd ? `  (in ${lastJob.cwd})` : ""), false);
  } else if (started > 0) {
    toast(`${started} track${started === 1 ? "" : "s"} ${queued === started ? "queued" : "queued / started"} — one command runs at a time` +
      (error ? ` · stopped at: ${error}` : ""), !!error);
  }
  await refreshJobs();
  refreshMissingStates();
  if (firstJobId) openRunPanel(firstJobId);
}

/* ---- command output panel (jobs) ---- */
let jobPollTimer = null;

async function refreshJobs() {
  try {
    const res = await api("/api/jobs");
    state.jobs = res.jobs || [];
  } catch (e) { /* keep the old list */ }
  updateOutputButton();
  return state.jobs;
}

function runningJob() { return (state.jobs || []).find(j => j.status === "running") || null; }
function queuedJobs() { return (state.jobs || []).filter(j => j.status === "queued"); }

/* is any job still running or queued?  keep polling while so */
function anyJobRunning() { return (state.jobs || []).some(j => j.status === "running" || j.status === "queued"); }

function updateOutputButton() {
  const jobs = state.jobs || [];
  const btn = $("#btn-output");
  const badge = $("#run-badge");
  if (!btn) return;
  btn.hidden = !jobs.length;
  const active = jobs.filter(j => j.status === "running" || j.status === "queued").length;
  if (badge) {
    badge.hidden = !active;
    badge.textContent = active ? String(active) : "";
  }
  // while anything is active, poll until everything has finished so the
  // queue keeps moving in this tab even when a different job is selected
  if (anyJobRunning()) startJobPoll(); else stopJobPoll();
}

function jobStatusText(job) {
  if (!job) return "";
  if (job.status === "running") return "running…";
  if (job.status === "queued") {
    const idx = queuedJobs().map(j => j.id).indexOf(job.id);
    return `queued${idx >= 0 ? ` (#${idx + 1} in queue)` : ""}`;
  }
  if (job.status === "done") return `done (exit 0)`;
  if (job.status === "failed") return job.returncode != null ? `failed (exit ${job.returncode})` : "failed";
  return job.status || "";
}

function jobLabel(job) {
  const t = job.title ? `${job.title}${job.artist ? " — " + job.artist : ""}` : job.spotify_id || job.id;
  const mark = job.status === "queued" ? "…" : job.status === "running" ? "⏳" : job.status === "done" ? "✓" : "✗";
  return `${mark} ${t}`;
}

function renderRunPanel() {
  const jobs = state.jobs || [];
  const job = jobs.find(j => j.id === state.activeJob) || jobs[0] || null;
  // after a reload state.activeJob is empty: adopt the job shown, so the
  // output (not just the selector) follows the visible job
  if (job && job.id !== state.activeJob) state.activeJob = job.id;
  const sel = $("#run-job-select");
  sel.innerHTML = jobs.map(j => `<option value="${esc(j.id)}" ${job && j.id === job.id ? "selected" : ""}>${esc(jobLabel(j))}</option>`).join("");
  const dot = $("#run-dot");
  const status = $("#run-status");
  const meta = $("#run-meta");
  const out = $("#run-output");
  if (!job) {
    dot.className = "run-dot";
    status.textContent = "";
    meta.textContent = "";
    out.textContent = "";
    return;
  }
  dot.className = "run-dot " + (job.status === "running" ? "running" : job.status === "queued" ? "queued" : job.status === "done" ? "done" : "failed");
  status.textContent = jobStatusText(job);
  status.className = "run-status " + job.status;
  const when = job.started_at ? new Date(job.started_at * 1000).toLocaleTimeString() : "";
  const running = runningJob();
  const queued = queuedJobs();
  const lines = [
    job.title ? `${job.title}${job.artist ? " — " + job.artist : ""}` : "",
    `$ ${job.command}`,
    job.cwd ? `in ${job.cwd}` : "",
    job.status === "queued"
      ? "waiting — another command is running; it starts automatically when that one finishes"
      : (job.started_at ? `started ${when}` : "") + (job.pid ? " · pid " + job.pid : "") + (job.ended_at && job.started_at ? " · " + (Math.max(0, job.ended_at - job.started_at)).toFixed(1) + "s" : ""),
    job.error ? `error: ${job.error}` : "",
    running && queued.length ? `queue: ${queued.length} waiting · now running: ${running.title || running.id}` : "",
  ].filter(Boolean);
  meta.textContent = lines.join("\n");
  const wasAtBottom = out.scrollTop + out.clientHeight >= out.scrollHeight - 24;
  const emptyText = job.status === "queued" ? "(queued — no output yet)" : "(no output yet)";
  const text = (job.output && job.output.length) ? job.output.join("\n") : emptyText;
  out.textContent = text;
  if (wasAtBottom || job.status === "running" || job.status === "queued") out.scrollTop = out.scrollHeight;
  // after a finished job: offer to add the downloaded file to its Traktor playlist
  if (job.status === "done" || job.status === "failed") {
    refreshImportStrip(job);
  } else {
    const el = $("#run-import");
    if (el) { el.hidden = true; el.innerHTML = ""; }
  }
}

function openRunPanel(jobId) {
  state.activeJob = jobId || (state.jobs[0] && state.jobs[0].id) || null;
  $("#run-panel").hidden = false;
  document.body.classList.add("has-run-panel");
  renderRunPanel();
  startJobPoll();
}

/* poll the whole job list while anything is running or queued: the running
   job's output, the queue (which moves on when a job finishes) and the
   queued jobs' status all update live */
async function pollActiveJob() {
  if (!anyJobRunning()) { stopJobPoll(); return; }
  const before = new Map((state.jobs || []).map(j => [j.id, j]));
  try {
    await refreshJobs();
  } catch (e) { /* keep polling */ }
  if (!$("#run-panel").hidden) renderRunPanel();
  markDoneJobs(before);
  refreshMissingStates();
  if (!anyJobRunning()) stopJobPoll();
}

/* when a job transitions from queued/running to finished, toast + update buttons */
function markDoneJobs(before) {
  for (const j of state.jobs || []) {
    const old = before.get(j.id);
    if (!old || old.status === j.status) continue;
    if ((old.status === "running" || old.status === "queued") &&
        (j.status === "done" || j.status === "failed")) {
      importPlanCache.delete(j.id);
      if (j.status === "done") toast(`Finished: ${j.title || j.spotify_id || j.id}`);
      else toast(`Failed: ${j.title || j.spotify_id || j.id} — ${j.error || ("exit " + j.returncode)}`, true);
    }
  }
}

function startJobPoll() {
  if (jobPollTimer) return;
  jobPollTimer = setInterval(pollActiveJob, 700);
}

function stopJobPoll() {
  if (jobPollTimer) { clearInterval(jobPollTimer); jobPollTimer = null; }
}

function closeRunPanel() {
  $("#run-panel").hidden = true;
  document.body.classList.remove("has-run-panel");
  // keep polling while jobs are still active so the queue continues
  if (!anyJobRunning()) stopJobPoll();
}

/* ---- run state on missing rows (queued/running/finished) ---- */
function refreshMissingStates() {
  const active = activeJobKeys();
  $$(".miss-row[data-missing-id]").forEach(row => {
    const key = `${row.dataset.missingLink || ""}|${row.dataset.missingId || ""}`;
    const job = active.get(key);
    row.classList.toggle("is-running", !!job && job.status === "running");
    row.classList.toggle("is-queued", !!job && job.status === "queued");
    const badge = row.querySelector(".miss-state");
    if (badge) {
      badge.textContent = job ? (job.status === "queued" ? "queued" : "running…") : "";
      badge.hidden = !job;
    }
    row.dataset.jobState = job ? job.status : "";
  });
}

/* ---- missing list UI state: one shared, configurable height + per-link
   collapse state (localStorage) ---- */
const DEFAULT_MISS_HEIGHT = 374;          // ~8 rows of 46px
const MIN_MISS_HEIGHT = 60;
const MAX_MISS_HEIGHT = 4000;

function missingHeight() {
  const h = Number(state.sources && state.sources.missing_height);
  return Number.isFinite(h) ? Math.max(MIN_MISS_HEIGHT, Math.min(MAX_MISS_HEIGHT, Math.round(h))) : DEFAULT_MISS_HEIGHT;
}

function missingUiKey(key) { return "po.missing." + key; }
function missingUiGet(key) {
  try {
    const raw = localStorage.getItem(missingUiKey(key));
    return raw ? JSON.parse(raw) : {};
  } catch (e) { return {}; }
}
function missingUiSet(key, patch) {
  const cur = missingUiGet(key);
  Object.assign(cur, patch);
  try { localStorage.setItem(missingUiKey(key), JSON.stringify(cur)); } catch (e) { /* ignore */ }
}

/* the small overview of the missing tracks: a collapsible list with
   thumbnails.  Every card uses the same (configurable) height; the height is
   changed by dragging any list's bottom edge or with the toolbar input. */
function previewMissing(l) {
  if (!l.missing_rows.length) return "";
  const key = linkKey(l);
  const ui = missingUiGet(key);
  const collapsed = !!ui.collapsed;
  const height = missingHeight();
  const rows = l.missing_rows.map(m => missingRow(m, key)).join("");
  const nChecked = checkedCount(key);
  const selectAll = `<button class="btn ghost small cm-checkall" data-check-all="${esc(key)}" title="Check or uncheck every missing track in this playlist">${nChecked ? "Uncheck all" : "Check all"}</button>`;
  return `<div class="card-missing-preview${collapsed ? " collapsed" : ""}" data-preview="${esc(key)}">
      <div class="cm-head" data-preview-toggle="${esc(key)}" title="${collapsed ? "Show" : "Collapse"} missing tracks">
        <span class="cm-caret" aria-hidden="true">${collapsed ? "▸" : "▾"}</span>
        <span class="cm-title">Missing from Traktor (${l.missing})</span>
        ${selectAll}
        <span class="cm-hint">${collapsed ? `${l.missing} hidden — click to expand` : `drag the bottom edge to resize (all cards: ${height}px)`}</span>
      </div>
      <div class="cm-toolbar">
        <span class="cm-checked" data-checked-count="${esc(key)}">${nChecked} checked</span>
        <button class="btn primary small cm-run-checked" data-run-checked="${esc(key)}" title="Run the active template for every checked track — one at a time, in order" ${nChecked ? "" : "disabled"}>▶ Run checked (${nChecked})</button>
        <button class="btn ghost small cm-clear-checked" data-clear-checked="${esc(key)}" title="Uncheck all tracks" ${nChecked ? "" : "disabled"}>Clear</button>
        <span class="cm-queue-hint">Runs one at a time; the rest wait in a queue.</span>
      </div>
      <div class="miss-list cm-body" data-preview-body="${esc(key)}" style="height:${height}px">${rows}</div>
    </div>`;
}

/* re-render the selection parts of a playlist's card list (count label,
   buttons, checkboxes) without rebuilding the rows */
function syncCheckedUi(key) {
  const set = checkedSet(key);
  const link = state.overview && state.overview.links.find(l => linkKey(l) === key);
  const total = link ? (link.missing_rows || []).filter(m => (m.spotify || {}).spotify_id).length : 0;
  const n = set.size;
  const q = cssEsc(key);
  $$(`[data-checked-count="${q}"]`).forEach(el => {
    el.textContent = n === total && total > 0 ? `All ${total} checked` : `${n} checked`;
  });
  $$(`[data-run-checked="${q}"]`).forEach(el => {
    el.disabled = !n;
    el.textContent = `▶ Run checked (${n})`;
  });
  $$(`[data-clear-checked="${q}"]`).forEach(el => { el.disabled = !n; });
  $$(`[data-check-all="${q}"]`).forEach(el => {
    el.textContent = n && n === total ? "Uncheck all" : "Check all";
  });
  $$(`[data-check-link="${q}"]`).forEach(el => {
    el.checked = set.has(el.dataset.check);
  });
  // the detail view's list, if open for this playlist
  if (state.detail && linkKey(state.detail) === key) {
    $$("#detail-body [data-missing-check]").forEach(el => { el.checked = set.has(el.dataset.missingCheck); });
    const btn = $("#detail-run-checked");
    if (btn) {
      btn.disabled = !n;
      btn.textContent = `▶ Run checked (${n})`;
    }
    const cnt = $("#detail-checked-count");
    if (cnt) cnt.textContent = `${n} checked`;
  }
}

/* run every checked missing track of a playlist (queued, one at a time) */
async function runChecked(linkKeyValue, btn) {
  const ids = [...checkedSet(linkKeyValue)];
  if (!ids.length) { toast("Check some missing tracks first", true); return; }
  await runTrackCommand(linkKeyValue, ids, btn);
}

/* check/uncheck one track */
function toggleChecked(key, spotifyId, on) {
  const set = checkedSet(key);
  if (on) set.add(spotifyId); else set.delete(spotifyId);
  syncCheckedUi(key);
}

/* check all missing tracks of a playlist, or uncheck them all */
function toggleCheckAll(key) {
  const link = state.overview && state.overview.links.find(l => linkKey(l) === key);
  const ids = (link ? link.missing_rows || [] : []).map(m => (m.spotify || {}).spotify_id).filter(Boolean);
  const set = checkedSet(key);
  const all = ids.length > 0 && ids.every(id => set.has(id));
  if (all) set.clear(); else ids.forEach(id => set.add(id));
  // the detail view's missing list is rebuilt below (it has its own select-all)
  if (state.detail && linkKey(state.detail) === key && ids.length) {
    ids.forEach(id => { const cb = document.getElementById("detail-cb-" + id); if (cb) cb.checked = set.has(id); });
    const btn = $("#detail-run-checked");
    if (btn) { btn.disabled = !set.size; btn.textContent = `▶ Run checked (${set.size})`; }
    const cnt = $("#detail-checked-count");
    if (cnt) cnt.textContent = `${set.size} checked`;
    const sel = $("#detail-check-all");
    if (sel) sel.textContent = set.size && set.size === ids.length ? "Uncheck all" : "Check all";
    syncCheckedUi(key);
    return;
  }
  syncCheckedUi(key);
}

/* ---- sort / own-order toolbar ---- */

function sortedLinks(ov) {
  const key = state.sort.key in SORTS ? state.sort.key : "missing";
  const dir = state.sort.dir === "asc" ? 1 : -1;
  const links = ov.links.slice();
  if (key === "own") {
    // ov.links is already in the saved own order
    return dir === -1 ? links.reverse() : links;
  }
  const get = SORTS[key].get;
  links.sort((a, b) => {
    const va = get(a), vb = get(b);
    if (va < vb) return -1 * dir;
    if (va > vb) return 1 * dir;
    return (a.name || "").localeCompare(b.name || "");
  });
  return links;
}

function renderToolbar(ov) {
  const sortSel = $("#sort-key");
  sortSel.innerHTML = Object.keys(SORTS).map(k =>
    `<option value="${k}" ${k === state.sort.key ? "selected" : ""}>${esc(SORTS[k].label)}</option>`).join("");
  const dirBtn = $("#sort-dir");
  const own = state.sort.key === "own";
  dirBtn.textContent = state.sort.dir === "asc" ? "↑" : "↓";
  dirBtn.disabled = false;
  dirBtn.title = "Sort direction (currently " + (state.sort.dir === "asc" ? "ascending" : "descending") + ")";
  $("#own-order-hint").hidden = !own;
  const hInput = $("#miss-height");
  if (hInput && document.activeElement !== hInput) hInput.value = missingHeight();
}

async function saveSort() {
  try {
    await api("/api/sort", { method: "POST", body: JSON.stringify({ key: state.sort.key, dir: state.sort.dir }) });
  } catch (e) { /* non-fatal: the UI state is already applied */ }
}

function onSortKeyChange() {
  const key = $("#sort-key").value;
  if (!(key in SORTS)) return;
  if (key !== "own") state.sort.dir = SORTS[key].def;
  state.sort.key = key;
  if (state.overview) renderCards(state.overview), renderToolbar(state.overview);
  saveSort();
}

function toggleSortDir() {
  state.sort.dir = state.sort.dir === "asc" ? "desc" : "asc";
  if (state.overview) { renderCards(state.overview); renderToolbar(state.overview); }
  saveSort();
}

async function moveLinkInOrder(key, delta) {
  const ov = state.overview;
  if (!ov) return;
  // the own order lives in ov.links (already in own order)
  const ids = ov.links.map(l => linkKey(l));
  const visible = sortedLinks(ov);
  const visIdx = visible.findIndex(l => linkKey(l) === key);
  const target = visible[visIdx + delta];
  if (!target) return;
  const a = ids.indexOf(key), b = ids.indexOf(linkKey(target));
  if (a < 0 || b < 0) return;
  [ids[a], ids[b]] = [ids[b], ids[a]];
  try {
    const res = await api("/api/order", { method: "POST", body: JSON.stringify({ order: ids }) });
    state.overview = res.overview;
    renderCards(state.overview);
  } catch (e) {
    toast(e.message, true);
  }
}

function renderCards(ov) {
  const cards = $("#cards");
  if (!ov.links.length) {
    cards.innerHTML = `<div class="empty">
        <h3>No playlists linked yet</h3>
        <p>Link a Spotify playlist to a Traktor playlist to see which one is missing the most tracks.</p>
        <p><button class="btn primary" id="empty-add">Link a playlist</button></p>
      </div>`;
    const b = $("#empty-add");
    if (b) b.addEventListener("click", () => openLinkModal());
    return;
  }
  const sorted = sortedLinks(ov);
  const own = state.sort.key === "own";
  cards.innerHTML = sorted.map((l, i) => {
    const key = linkKey(l);
    const topClass = i === 0 && l.missing > 0 && state.sort.key === "missing" ? " top" : "";
    const spWarn = l.spotify.exists ? "" : `<span class="chip warn">Spotify data not loaded</span>`;
    const trWarn = l.traktor.exists ? "" : `<span class="chip warn">Traktor playlist not found</span>`;
    const spErr = l.spotify.error ? `<div class="hint" style="color:var(--amber);margin-top:4px">${esc(l.spotify.error)}</div>` : "";
    const moveBtns = own ? `
      <span class="move-btns">
        <button class="btn ghost small" data-act="up" title="Move up in your order" ${i === 0 ? "disabled" : ""}>↑</button>
        <button class="btn ghost small" data-act="down" title="Move down in your order" ${i === sorted.length - 1 ? "disabled" : ""}>↓</button>
      </span>` : "";
    return `<article class="card${topClass}" data-key="${esc(key)}">
      <div class="card-head">
        <div class="card-title">
          <div class="rank">${i + 1}</div>
          <div class="card-links">
            <h3>${esc(l.name)}</h3>
            <div class="ln"><span class="chip sp">Spotify</span> <b>${esc(l.spotify.name || key)}</b> ${l.spotify.exists ? `${l.total} tracks` : ""} ${spWarn}</div>
            <div class="ln"><span class="chip tr">Traktor</span> <b>${esc(l.traktor.playlist || "—")}</b> ${l.traktor.exists ? `${l.traktor.tracks} tracks` : ""} ${trWarn}</div>
            ${spErr}
          </div>
        </div>
        <div class="card-right">
          ${moveBtns}
          <div class="big-pct ${pctColor(l)}">${pct(l.coverage)}<small> in Traktor</small></div>
        </div>
      </div>
      ${barHtml(l)}
      <div class="card-foot">
        <div class="metrics">
          <div class="metric"><div class="mk">Spotify</div><div class="mv">${l.total}</div></div>
          <div class="metric"><div class="mk">In Traktor</div><div class="mv ok">${l.matched}</div></div>
          <div class="metric"><div class="mk">Missing</div><div class="mv miss">${l.missing}</div></div>
          <div class="metric"><div class="mk">Extra in Traktor</div><div class="mv">${l.extra_count}</div></div>
          ${l.ignored_count ? `<div class="metric"><div class="mk">Ignored extras</div><div class="mv" style="color:var(--faint)">${l.ignored_count}</div></div>` : ""}
          ${l.ignored_missing_count ? `<div class="metric"><div class="mk">Ignored missing</div><div class="mv" style="color:var(--faint)">${l.ignored_missing_count}</div></div>` : ""}
        </div>
        <div class="card-actions">
          <button class="btn ghost small" data-act="spot-refresh" title="Fetch this Spotify playlist again from the API">Refresh Spotify</button>
          <button class="btn ghost small" data-act="view">View tracks</button>
          <button class="btn ghost small" data-act="edit">Edit link</button>
          <button class="btn ghost small danger" data-act="delete">Unlink</button>
        </div>
      </div>
      ${previewMissing(l)}
    </article>`;
  }).join("");

  // card events (delegated)
  cards.querySelectorAll("[data-act]").forEach(btn => {
    btn.addEventListener("click", () => {
      const card = btn.closest(".card");
      const key = card.dataset.key;
      const link = ov.links.find(l => linkKey(l) === key);
      const act = btn.dataset.act;
      if (!link) return;
      if (act === "view") openDetail(link);
      if (act === "edit") openLinkModal(link);
      if (act === "delete") deleteLink(link);
      if (act === "spot-refresh") refreshOneSpotify(link.spotify.id, btn);
      if (act === "up") moveLinkInOrder(key, -1);
      if (act === "down") moveLinkInOrder(key, 1);
    });
  });
  cards.querySelectorAll("[data-open]").forEach(el => {
    el.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const link = ov.links.find(l => linkKey(l) === el.dataset.open);
      if (link) openDetail(link);
    });
  });
  cards.querySelectorAll(".card").forEach(card => wirePreview(card));
  refreshMissingStates();
}

/* wire the missing preview of one card: collapse toggle + shared height */
function wirePreview(card) {
  const key = card.dataset.key;
  const head = card.querySelector("[data-preview-toggle]");
  if (head && !head.dataset.wired) {
    head.dataset.wired = "1";
    head.addEventListener("click", () => {
      const ui = missingUiGet(key);
      missingUiSet(key, { collapsed: !ui.collapsed });
      const link = state.overview && state.overview.links.find(l => linkKey(l) === key);
      const preview = card.querySelector(".card-missing-preview");
      if (link && preview) {
        preview.outerHTML = previewMissing(link);
        wirePreview(card);
        refreshMissingStates();
      }
    });
  }
  // ▶ run buttons on the missing rows (re-wired whenever the preview is re-rendered)
  card.querySelectorAll(".card-missing-preview [data-run]").forEach(btn => {
    if (btn.dataset.runWired) return;
    btn.dataset.runWired = "1";
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      runTrackCommand(btn.dataset.runLink, btn.dataset.run, btn);
    });
  });
  // checkboxes + select-all + run-checked on the card's missing list
  card.querySelectorAll(".card-missing-preview [data-check]").forEach(cb => {
    if (cb.dataset.checkWired) return;
    cb.dataset.checkWired = "1";
    cb.addEventListener("click", (ev) => ev.stopPropagation());
    cb.addEventListener("change", () => toggleChecked(cb.dataset.checkLink, cb.dataset.check, cb.checked));
  });
  card.querySelectorAll("[data-check-all]").forEach(btn => {
    if (btn.dataset.checkAllWired) return;
    btn.dataset.checkAllWired = "1";
    btn.addEventListener("click", (ev) => { ev.stopPropagation(); toggleCheckAll(btn.dataset.checkAll); });
  });
  card.querySelectorAll("[data-run-checked]").forEach(btn => {
    if (btn.dataset.runCheckedWired) return;
    btn.dataset.runCheckedWired = "1";
    btn.addEventListener("click", (ev) => { ev.stopPropagation(); runChecked(btn.dataset.runChecked, btn); });
  });
  card.querySelectorAll("[data-clear-checked]").forEach(btn => {
    if (btn.dataset.clearCheckedWired) return;
    btn.dataset.clearCheckedWired = "1";
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      checkedSet(btn.dataset.clearChecked).clear();
      syncCheckedUi(btn.dataset.clearChecked);
    });
  });
  const body = card.querySelector("[data-preview-body]");
  if (!body || body.dataset.wired) return;
  body.dataset.wired = "1";
  let timer = null;
  const save = () => {
    // The native resize handle writes the new height into the element's inline
    // style.  Use that value (not the rendered height, which CSS max-height
    // (75vh) can cap in a short window — that must never shrink the shared
    // height).
    const raw = body.style.height;
    if (!raw) return;
    const inline = Math.round(parseFloat(raw));
    if (!Number.isFinite(inline) || inline < MIN_MISS_HEIGHT) return;
    if (inline > window.innerHeight * 0.75 + 1) return;   // capped by layout, not a drag
    if (inline !== missingHeight()) setMissingHeight(inline);   // all cards + persist
  };
  // a ResizeObserver fires when the user drags the native resize handle
  if (window.ResizeObserver) {
    const ro = new ResizeObserver(() => {
      clearTimeout(timer);
      timer = setTimeout(save, 200);
    });
    ro.observe(body);
  } else {
    body.addEventListener("mouseup", save);
  }
}

/* change the shared missing-list height: update all cards + persist in config */
let missingHeightSave = null;
function setMissingHeight(height, persist = true) {
  const h = Math.max(MIN_MISS_HEIGHT, Math.min(MAX_MISS_HEIGHT, Math.round(Number(height) || DEFAULT_MISS_HEIGHT)));
  if (state.sources) state.sources.missing_height = h;
  $$(".cm-body").forEach(el => { el.style.height = h + "px"; });
  $$(".cm-hint").forEach(el => {
    const card = el.closest(".card-missing-preview");
    if (card && !card.classList.contains("collapsed")) el.textContent = `drag the bottom edge to resize (all cards: ${h}px)`;
  });
  const input = $("#miss-height");
  if (input && document.activeElement !== input) input.value = h;
  if (!persist) return;
  clearTimeout(missingHeightSave);
  missingHeightSave = setTimeout(async () => {
    try {
      await api("/api/missing_height", { method: "POST", body: JSON.stringify({ height: h }) });
    } catch (e) { toast(e.message, true); }
  }, 250);
}

async function refreshOneSpotify(id, btn) {
  if (!id) { toast("This link has no Spotify playlist id", true); return; }
  if (btn) { btn.disabled = true; btn.textContent = "Refreshing…"; }
  try {
    const res = await api("/api/spotify/refresh", { method: "POST", body: JSON.stringify({ id }) });
    if (res.ok) {
      toast(`Refreshed “${res.name}” — ${res.tracks} tracks`);
      await loadOverview();
    } else {
      toast(res.error || "Could not refresh playlist", true);
    }
  } catch (e) {
    toast(e.message, true);
  } finally {
    if (btn && btn.isConnected) { btn.disabled = false; btn.textContent = "Refresh Spotify"; }
  }
}

async function refreshAllSpotify() {
  const btn = $("#btn-spotify-refresh");
  const links = (state.overview && state.overview.links) || [];
  const ids = [...new Set(links.map(l => l.spotify.id).filter(Boolean))];
  if (!ids.length) { toast("No linked Spotify playlists to refresh", true); return; }
  btn.disabled = true;
  let ok = 0, failed = 0, lastError = "";
  for (const id of ids) {
    try {
      const res = await api("/api/spotify/refresh", { method: "POST", body: JSON.stringify({ id }) });
      if (res.ok) ok++; else { failed++; lastError = res.error || "error"; }
    } catch (e) { failed++; lastError = e.message; }
  }
  btn.disabled = false;
  await loadOverview();
  await loadSources();
  toast(`Spotify: ${ok} refreshed${failed ? `, ${failed} failed — ${lastError}` : ""}`, failed > 0);
}

/* ------------------------------------------------------------------ */
/* detail view */
/* ------------------------------------------------------------------ */

function openDetail(link) {
  state.detail = link;
  $("#detail-title").textContent = link.name;
  $("#detail-kicker").textContent = "Playlist comparison";
  $("#detail-meta").innerHTML = `
    <span class="chip sp">Spotify: <b>${esc(link.spotify.name || link.spotify.id)}</b> · ${link.total} tracks</span>
    <span class="chip tr">Traktor: <b>${esc(link.traktor.playlist || "—")}</b> · ${link.traktor.tracks} tracks</span>
    ${link.traktor.exists ? "" : `<span class="chip warn">Traktor playlist not found</span>`}
    ${link.spotify.exists ? "" : `<span class="chip warn">Spotify data not loaded</span>`}`;
  refreshDetailHeader();
  $("#detail-overlay").hidden = false;
  document.body.style.overflow = "hidden";
  renderDetailTab("missing");
  setDetailTab("missing");
}

function setDetailTab(name) {
  $$("#detail-tabs .tab").forEach(t => t.classList.toggle("active", t.dataset.tab === name));
}

function spThumb(sp, cls = "t-thumb") {
  return sp && sp.image
    ? `<img class="${cls}" src="${esc(sp.image)}" alt="" loading="lazy" onerror="this.style.visibility='hidden'">`
    : `<span class="${cls} ph" aria-hidden="true"></span>`;
}

function renderDetailTab(name) {
  const link = state.detail;
  if (!link) return;
  const body = $("#detail-body");
  const key = linkKey(link);
  if (name === "missing") {
    const missing = link.missing_rows || [];
    const ignoredMissing = link.ignored_missing_rows || [];
    if (!missing.length && !ignoredMissing.length) {
      body.innerHTML = `<div class="empty" style="padding:30px"><h3>Nothing missing 🎉</h3><p>Every Spotify track in this playlist is in the linked Traktor playlist.</p></div>`;
      return;
    }
    const set = checkedSet(key);
    let html = "";
    if (!missing.length) {
      html += `<div class="empty" style="padding:22px"><h3>All remaining missing tracks are ignored</h3><p>Un-ignore a track below to count it as missing again.</p></div>`;
    } else {
      const totalIds = missing.map(m => (m.spotify || {}).spotify_id).filter(Boolean);
      const allChecked = totalIds.length > 0 && totalIds.every(id => set.has(id));
      const nChecked = set.size;
      html += `<div class="cm-toolbar detail-toolbar">
          <button class="btn ghost small" id="detail-check-all" title="Check or uncheck every missing track">${allChecked ? "Uncheck all" : "Check all"}</button>
          <span class="cm-checked" id="detail-checked-count">${nChecked} checked</span>
          <button class="btn primary small" id="detail-run-checked" title="Run the active template for every checked track — one at a time, in order" ${nChecked ? "" : "disabled"}>▶ Run checked (${nChecked})</button>
          <span class="cm-queue-hint">Runs one at a time; the rest wait in a queue.</span>
        </div>`;
      // "add / fix all to Traktor": files already on disk for the missing
      // tracks are added to the Traktor playlist in one go (plan comes from
      // /api/traktor/import {playlist_id})
      html += `<div class="traktor-bar" id="detail-traktor-bar" data-traktor-bar="${esc(key)}"></div>`;
      html += `<div class="miss-list detail-miss-list">` +
        missing.map(m => {
          const sp = m.spotify || {};
          const runBtn = sp.spotify_id
            ? `<button class="btn ghost small run-btn" data-missing="run" data-run-id="${esc(sp.spotify_id)}" title="${esc(commandLabel())}">▶ Run</button>`
            : "";
          const cb = sp.spotify_id
            ? `<input type="checkbox" class="miss-check" id="detail-cb-${esc(sp.spotify_id)}" data-missing-check="${esc(sp.spotify_id)}" title="Select for running" ${set.has(sp.spotify_id) ? "checked" : ""}>`
            : "";
          return `<div class="miss-row static" data-missing-id="${esc(sp.spotify_id || "")}" data-missing-link="${esc(key)}">
            ${cb}${spThumb(sp, "miss-thumb")}
            <div class="miss-text">
              <div class="miss-title">${esc(sp.title)}</div>
              <div class="miss-artist">${esc(sp.artist || "")}${sp.album ? ` · ${esc(sp.album)}` : ""}</div>
            </div>
            <span class="miss-state" hidden></span>
            <div class="miss-num">#${m.index}</div>
            ${runBtn}
            <button class="btn ghost small" data-missing="ignore" title="Ignore this track — it is no longer counted as missing">Ignore</button>
          </div>`;
        }).join("") + `</div>`;
    }
    if (ignoredMissing.length) {
      html += `<div class="ignored-head">Ignored missing (${ignoredMissing.length}) — not counted</div>` +
        `<div class="miss-list detail-miss-list ignored-tbl">` +
        ignoredMissing.map(m => {
          const sp = m.spotify || {};
          return `<div class="miss-row static" data-missing-id="${esc(sp.spotify_id || "")}">
            ${spThumb(sp, "miss-thumb")}
            <div class="miss-text">
              <div class="miss-title" style="color:var(--faint)">${esc(sp.title)}</div>
              <div class="miss-artist">${esc(sp.artist || "")}${sp.album ? ` · ${esc(sp.album)}` : ""}</div>
            </div>
            <div class="miss-num">#${m.index}</div>
            <button class="btn ghost small" data-missing="unignore" title="Count this track as missing again">Un-ignore</button>
          </div>`;
        }).join("") + `</div>`;
    }
    body.innerHTML = html;
    body.querySelectorAll("[data-missing]").forEach(btn => {
      btn.addEventListener("click", () => {
        const row = btn.closest(".miss-row");
        const spId = row && row.dataset.missingId;
        if (!spId) return;
        if (btn.dataset.missing === "run") { runTrackCommand(key, spId, btn); return; }
        doIgnoreMissing(link, spId, btn.dataset.missing === "ignore");
      });
    });
    body.querySelectorAll("[data-missing-check]").forEach(cb => {
      cb.addEventListener("change", () => toggleChecked(key, cb.dataset.missingCheck, cb.checked));
    });
    const selAll = $("#detail-check-all");
    if (selAll) selAll.addEventListener("click", () => toggleCheckAll(key));
    const runChk = $("#detail-run-checked");
    if (runChk) runChk.addEventListener("click", () => runChecked(key, runChk));
    refreshMissingStates();
    loadDetailTraktorPlan(key);
  } else if (name === "matched") {
    if (!link.matched_rows.length) {
      body.innerHTML = `<div class="empty" style="padding:30px"><h3>No matches</h3><p>Nothing from the Spotify playlist matched a Traktor track.</p></div>`;
      return;
    }
    body.innerHTML = `<table class="tbl"><thead><tr><th>#</th><th>Spotify track</th><th>Traktor track</th><th>File</th><th>Score</th></tr></thead><tbody>` +
      link.matched_rows.map(m => `<tr>
        <td class="num">${m.index}</td>
        <td><div class="t-track"><span class="t-thumb-wrap">${spThumb(m.spotify)}</span><div><div class="t-title">${esc(m.spotify.title)}</div><div class="t-artist">${esc(m.spotify.artist || "")}</div></div></div></td>
        <td><div class="t-title">${esc(m.traktor.title)}</div><div class="t-artist">${esc(m.traktor.artist || "")}</div></td>
        <td><div class="t-path" title="${esc(m.traktor.path)}">${esc(shortPath(m.traktor.path, 42))} ${m.traktor.exists ? "" : `<span class="chip err">file missing</span>`}</div></td>
        <td>${m.manual ? `<span class="chip sp" title="Merged manually — the extra is treated as this Spotify track">merged</span>`
          : m.auto_merged ? `<span class="chip sp" title="Auto-merged: the Traktor extra has the same title and duration as this Spotify track">merged ✨</span>`
          : `<span class="score-pill ${scoreClass(m.score)}">${m.score.toFixed(2)}</span>`}</td>
      </tr>`).join("") + `</tbody></table>`;
  } else {
    const extras = link.extra_rows || [];
    const ignored = link.ignored_rows || [];
    if (!extras.length && !ignored.length) {
      body.innerHTML = `<div class="empty" style="padding:30px"><h3>No extra tracks</h3><p>The Traktor playlist has no tracks beyond the Spotify playlist.</p></div>`;
      return;
    }
    const mergedKeys = new Set(Object.keys(link.merges || {}));
    body.innerHTML = `<table class="tbl"><thead><tr><th>#</th><th>Traktor track</th><th>File</th><th>On disk</th><th>Actions</th></tr></thead><tbody>` +
      extras.map((e, i) => `<tr data-extra-key="${esc(e.key)}">
        <td class="num">${i + 1}</td>
        <td><div class="t-title">${esc(e.title)} ${mergedKeys.has(e.key) ? `<span class="chip warn" title="This extra is merged to a Spotify track that is already matched by another Traktor entry — it stays an extra (only one Traktor entry can match a Spotify track)">merged to a track that's already matched</span>` : ""}</div><div class="t-artist">${esc(e.artist || "")}</div></td>
        <td><div class="t-path" title="${esc(e.path)}">${esc(shortPath(e.path, 36))}</div></td>
        <td>${e.exists ? `<span class="chip sp">present</span>` : `<span class="chip err">missing</span>`}</td>
        <td class="extra-actions">
          <button class="btn ghost small" data-extra="add" title="Search Spotify and add this track to the playlist">＋ Spotify</button>
          <button class="btn ghost small" data-extra="merge" title="Merge with a Spotify track in this playlist">Merge…</button>
          <button class="btn ghost small" data-extra="ignore" title="Ignore this extra (not counted)">Ignore</button>
        </td>
      </tr>`).join("") + `</tbody></table>`;
    if (ignored.length) {
      body.insertAdjacentHTML("beforeend",
        `<div class="ignored-head">Ignored extras (${ignored.length}) — not counted</div>` +
        `<table class="tbl ignored-tbl"><tbody>` +
        ignored.map(e => `<tr data-extra-key="${esc(e.key)}">
          <td class="num">•</td>
          <td><div class="t-title" style="color:var(--faint)">${esc(e.title)}</div><div class="t-artist">${esc(e.artist || "")}</div></td>
          <td class="t-path" title="${esc(e.path)}">${esc(shortPath(e.path, 36))}</td>
          <td></td>
          <td class="extra-actions"><button class="btn ghost small" data-extra="unignore">Un-ignore</button></td>
        </tr>`).join("") + `</tbody></table>`);
    }
    // wire extra actions
    body.querySelectorAll("[data-extra]").forEach(btn => {
      btn.addEventListener("click", () => {
        const tr = btn.closest("tr");
        const tkey = tr && tr.dataset.extraKey;
        const act = btn.dataset.extra;
        const row = [...(link.extra_rows || []), ...(link.ignored_rows || [])].find(e => e.key === tkey) || {};
        if (act === "ignore") doIgnoreExtra(link, tkey, true);
        if (act === "unignore") doIgnoreExtra(link, tkey, false);
        if (act === "add") openSearchModal(link, row);
        if (act === "merge") openMergeModal(link, row);
      });
    });
  }
}

async function doIgnoreExtra(link, traktorKey, ignore) {
  try {
    const res = await api("/api/extras/ignore", { method: "POST", body: JSON.stringify({
      playlist_id: linkKey(link), traktor_key: traktorKey, ignore,
    }) });
    afterOverviewUpdate(res.overview);
    toast(ignore ? "Extra ignored" : "Extra restored");
  } catch (e) { toast(e.message, true); }
}

async function doIgnoreMissing(link, spotifyTrackId, ignore) {
  try {
    const res = await api("/api/extras/ignore_missing", { method: "POST", body: JSON.stringify({
      playlist_id: linkKey(link), spotify_id: spotifyTrackId, ignore,
    }) });
    afterOverviewUpdate(res.overview);
    toast(ignore ? "Missing track ignored" : "Track counted as missing again");
  } catch (e) { toast(e.message, true); }
}

async function doMergeExtra(link, traktorKey, spotifyId) {
  try {
    const res = await api("/api/extras/merge", { method: "POST", body: JSON.stringify({
      playlist_id: linkKey(link), traktor_key: traktorKey, spotify_id: spotifyId,
    }) });
    afterOverviewUpdate(res.overview);
    if (!spotifyId) { toast("Merge removed"); return; }
    // is the extra gone from the extra list (the merge took effect)?
    const fresh = (res.overview.links || []).find(l => linkKey(l) === linkKey(link));
    const stillExtra = fresh && (fresh.extra_rows || []).some(e => e.key === traktorKey);
    toast(stillExtra
      ? "Merged — that Spotify track is already matched by another Traktor entry, so this extra stays an extra"
      : "Merged with Spotify track");
  } catch (e) { toast(e.message, true); }
}

/* refresh the overview after a mutation and keep the open detail view alive */
function afterOverviewUpdate(ov) {
  state.overview = ov;
  pruneChecked();
  renderSummary(state.overview);
  renderToolbar(state.overview);
  renderCards(state.overview);
  if (state.detail) {
    const fresh = (ov.links || []).find(l => linkKey(l) === linkKey(state.detail));
    if (fresh) {
      state.detail = fresh;
      refreshDetailHeader();
      renderDetailTab(currentDetailTab());
    } else {
      closeDetail();
    }
  }
}

function currentDetailTab() {
  const t = $$("#detail-tabs .tab.active")[0];
  return t ? t.dataset.tab : "missing";
}

function refreshDetailHeader() {
  const link = state.detail;
  if (!link) return;
  $("#cnt-missing").textContent = link.missing;
  $("#cnt-matched").textContent = link.matched;
  $("#cnt-extra").textContent = link.extra_count;
  $("#detail-stats").innerHTML = `
    <div class="stat"><div class="k">Coverage</div><div class="v" style="color:${pctColor(link) === "green" ? "var(--green)" : pctColor(link) === "amber" ? "var(--amber)" : "var(--red)"}">${pct(link.coverage)}</div></div>
    <div class="stat"><div class="k">In Traktor</div><div class="v" style="color:var(--green)">${link.matched}</div></div>
    <div class="stat"><div class="k">Missing</div><div class="v" style="color:var(--red)">${link.missing}${link.ignored_missing_count ? ` <small style="font-size:11px;color:var(--faint)">+${link.ignored_missing_count} ignored</small>` : ""}</div></div>
    <div class="stat"><div class="k">Extra in Traktor</div><div class="v">${link.extra_count}${link.ignored_count ? ` <small style="font-size:11px;color:var(--faint)">+${link.ignored_count} ignored</small>` : ""}</div></div>`;
}

function closeDetail() {
  $("#detail-overlay").hidden = true;
  document.body.style.overflow = "";
  state.detail = null;
  detailTraktorPlan = null;      // re-plan next time the view opens
}

/* ------------------------------------------------------------------ */
/* add extra to Spotify: search + verify title & artist                */
/* ------------------------------------------------------------------ */

let searchState = { link: null, extra: null, results: [], selected: null };

function openSearchModal(link, extra) {
  searchState = { link, extra, results: [], selected: null };
  $("#search-target").innerHTML = `
    <span class="chip tr">Traktor extra</span> <b>${esc(extra.title || "")}</b>${extra.artist ? " — " + esc(extra.artist) : ""}
    <span class="chip sp" style="margin-left:6px">→ ${esc(link.spotify.name || link.name)}</span>`;
  $("#search-results").innerHTML = "";
  $("#search-status").textContent = "";
  $("#search-verify").hidden = true;
  $("#search-verify").innerHTML = "";
  $("#search-add").disabled = true;
  // pre-fill the query from the Traktor title/artist
  $("#search-query").value = [extra.title, extra.artist].filter(Boolean).join(" ").trim();
  $("#search-overlay").hidden = false;
  document.body.style.overflow = "hidden";
  if ($("#search-query").value) doSearch();
}

function closeSearchModal() {
  $("#search-overlay").hidden = true;
  document.body.style.overflow = "";
  searchState = { link: null, extra: null, results: [], selected: null };
}

/* how well a Spotify search result fits the Traktor extra (title+artist) */
function verifyExtraResult(result, extra) {
  const norm = s => (s || "").toLowerCase().replace(/\s*[\(\[].*?[\)\]]/g, "").replace(/[^a-z0-9]+/g, " ").trim();
  const words = s => new Set(norm(s).split(" ").filter(w => w.length >= 3));
  const sim = (a, b) => {
    a = norm(a); b = norm(b);
    if (!a || !b) return 0;
    if (a === b) return 1;
    const A = words(a), B = words(b);
    let shared = 0; A.forEach(w => { if (B.has(w)) shared++; });
    return shared / Math.max(A.size, B.size, 1);
  };
  const t = sim(extra.title, result.title);
  const a = sim(extra.artist, result.artist);
  const ok = t >= 0.6 && (a >= 0.5 || !norm(extra.artist));
  const strong = t >= 0.85 && (a >= 0.85 || !norm(extra.artist));
  return { t, a, ok, strong };
}

async function doSearch() {
  const q = $("#search-query").value.trim();
  if (!q) return;
  const status = $("#search-status");
  status.className = "search-status";
  status.textContent = "Searching Spotify…";
  $("#search-results").innerHTML = "";
  $("#search-verify").hidden = true;
  $("#search-add").disabled = true;
  try {
    const res = await api("/api/spotify/search", { method: "POST", body: JSON.stringify({ q, limit: 10 }) });
    if (!res.ok) {
      status.className = "search-status err";
      status.textContent = res.error || "Search failed";
      return;
    }
    searchState.results = res.results || [];
    if (!searchState.results.length) {
      status.className = "search-status warn";
      status.textContent = "No tracks found on Spotify for “" + q + "”.";
      return;
    }
    status.className = "search-status";
    status.textContent = `${searchState.results.length} results — check title and artist before adding.`;
    renderSearchResults();
  } catch (e) {
    status.className = "search-status err";
    status.textContent = e.message;
  }
}

function renderSearchResults() {
  const extra = searchState.extra || {};
  const box = $("#search-results");
  box.innerHTML = searchState.results.map((r, i) => {
    const v = verifyExtraResult(r, extra);
    const badge = v.strong
      ? `<span class="verify ok">✓ title &amp; artist match</span>`
      : v.ok
      ? `<span class="verify warn">~ check title/artist</span>`
      : `<span class="verify bad">✗ different title/artist</span>`;
    const dur = r.duration_ms ? `${Math.floor(r.duration_ms / 60000)}:${String(Math.floor(r.duration_ms / 1000) % 60).padStart(2, "0")}` : "";
    return `<div class="search-hit${searchState.selected === r.spotify_id ? " sel" : ""}" data-i="${i}">
        ${spThumb({ image: r.image }, "miss-thumb")}
        <div class="miss-text">
          <div class="miss-title">${esc(r.title)} <span class="hit-dur">${dur}</span></div>
          <div class="miss-artist">${esc(r.artist)}${r.album ? ` · ${esc(r.album)}` : ""}</div>
        </div>
        ${badge}
      </div>`;
  }).join("");
  box.querySelectorAll(".search-hit").forEach(el => {
    el.addEventListener("click", () => {
      searchState.selected = searchState.results[Number(el.dataset.i)].spotify_id;
      box.querySelectorAll(".search-hit").forEach(x => x.classList.toggle("sel", x === el));
      showSearchVerify();
    });
  });
}

function showSearchVerify() {
  const r = searchState.results.find(x => x.spotify_id === searchState.selected);
  const extra = searchState.extra || {};
  const vbox = $("#search-verify");
  if (!r) { vbox.hidden = true; vbox.innerHTML = ""; $("#search-add").disabled = true; return; }
  const v = verifyExtraResult(r, extra);
  const extraLine = `<div class="verify-row"><span class="vk">Traktor extra</span><span class="vv">${esc(extra.title || "")} <em>${esc(extra.artist || "")}</em></span></div>`;
  const spotLine = `<div class="verify-row"><span class="vk">Spotify track</span><span class="vv">${esc(r.title)} <em>${esc(r.artist)}</em></span></div>`;
  const verdict = v.strong
    ? `<div class="verify-verdict ok">✓ Title and artist match — safe to add.</div>`
    : v.ok
    ? `<div class="verify-verdict warn">~ Close, but check the title/artist above before adding.</div>`
    : `<div class="verify-verdict bad">✗ This does not look like the same track (title and/or artist differ). Only add if you are sure.</div>`;
  vbox.innerHTML = `<div class="verify-title">Verify this is the right track</div>${extraLine}${spotLine}${verdict}
    <label class="verify-ack"><input type="checkbox" id="verify-ack" ${v.strong ? "checked" : ""}> I checked that title and artist are correct</label>`;
  vbox.hidden = false;
  const ack = $("#verify-ack");
  const updateBtn = () => { $("#search-add").disabled = !ack.checked; };
  ack.addEventListener("change", updateBtn);
  updateBtn();
}

async function addSelectedSearchResult() {
  const r = searchState.results.find(x => x.spotify_id === searchState.selected);
  const link = searchState.link;
  if (!r || !link) return;
  const btn = $("#search-add");
  btn.disabled = true;
  btn.textContent = "Adding…";
  try {
    const res = await api("/api/spotify/add", { method: "POST", body: JSON.stringify({
      playlist_id: linkKey(link), spotify_id: r.spotify_id,
    }) });
    if (!res.ok) {
      toast(res.error || "Could not add the track", true);
      btn.disabled = false; btn.textContent = "Add to playlist";
      return;
    }
    closeSearchModal();
    afterOverviewUpdate(res.overview);
    toast(`Added “${r.title}” to “${link.spotify.name || link.name}”`);
  } catch (e) {
    toast(e.message, true);
    btn.disabled = false; btn.textContent = "Add to playlist";
  }
}

/* ------------------------------------------------------------------ */
/* merge an extra with a Spotify track of the playlist                 */
/* ------------------------------------------------------------------ */

let mergeState = { link: null, extra: null };

function openMergeModal(link, extra) {
  mergeState = { link, extra };
  $("#merge-target").innerHTML = `
    <span class="chip tr">Traktor extra</span> <b>${esc(extra.title || "")}</b>${extra.artist ? " — " + esc(extra.artist) : ""}`;
  $("#merge-filter").value = "";
  renderMergeList();
  $("#merge-overlay").hidden = false;
  document.body.style.overflow = "hidden";
}

function closeMergeModal() {
  $("#merge-overlay").hidden = true;
  document.body.style.overflow = "";
  mergeState = { link: null, extra: null };
}

/* Spotify tracks a merge can target: everything in the playlist that is not
   already matched automatically (missing rows) plus the matched ones */
function renderMergeList() {
  const link = mergeState.link;
  if (!link) return;
  const q = ($("#merge-filter").value || "").trim().toLowerCase();
  const rows = [];
  (link.missing_rows || []).forEach(m => rows.push({ ...m.spotify, missing: true }));
  (link.matched_rows || []).forEach(m => rows.push({ ...m.spotify, missing: false }));
  const filtered = rows.filter(r => !q || `${r.title} ${r.artist}`.toLowerCase().includes(q));
  const box = $("#merge-list");
  if (!filtered.length) {
    box.innerHTML = `<div class="hint" style="padding:8px">No Spotify tracks match “${esc(q)}”.</div>`;
    return;
  }
  box.innerHTML = filtered.map(r => `
    <div class="merge-hit" data-spotify-id="${esc(r.spotify_id)}" data-title="${esc(r.title)}">
      ${spThumb({ image: r.image }, "miss-thumb")}
      <div class="miss-text">
        <div class="miss-title">${esc(r.title)}</div>
        <div class="miss-artist">${esc(r.artist)}${r.album ? ` · ${esc(r.album)}` : ""}</div>
      </div>
      ${r.missing ? `<span class="chip err">missing</span>` : `<span class="chip sp">in Traktor</span>`}
    </div>`).join("");
  box.querySelectorAll(".merge-hit").forEach(el => {
    el.addEventListener("click", async () => {
      const spId = el.dataset.spotifyId;
      const tkey = mergeState.extra ? mergeState.extra.key : "";
      closeMergeModal();
      await doMergeExtra(link, tkey, spId);
    });
  });
}

/* ------------------------------------------------------------------ */
/* spotify connection */
/* ------------------------------------------------------------------ */

function renderSpotifyState() {
  const st = state.sources && state.sources.spotify;
  if (!st) return;
  $("#redirect-uri").textContent = state.sources.redirect_uri || "http://127.0.0.1:5173/callback";
  const box = $("#spotify-state");
  if (st.connected) {
    box.innerHTML = `<span class="dot ok"></span><span class="who">Connected to Spotify <b>${esc(st.scope || "")}</b></span>`;
  } else {
    box.innerHTML = `<span class="dot warn"></span><span class="who">Not connected to Spotify</span>`;
  }
  const cid = state.sources.spotify_client_id || "";
  const input = $("#set-client-id");
  if (document.activeElement !== input) input.value = cid;
  $("#btn-connect").textContent = st.connected ? "Reconnect Spotify" : "Connect Spotify";
  const hint = $("#spotify-hint");
  if (!cid) {
    hint.textContent = "Step 1: create an app at developer.spotify.com/dashboard, paste its Client ID above, register the redirect URI, then click Connect.";
  } else if (!st.connected) {
    hint.textContent = "Step 2: click Connect Spotify and approve access in the window that opens.";
  } else {
    hint.textContent = "Connected. Open the link dialog to pick playlists from your library.";
  }
}

async function saveClientId() {
  const cid = $("#set-client-id").value.trim();
  try {
    const res = await api("/api/config", { method: "POST", body: JSON.stringify({ spotify_client_id: cid }) });
    state.sources = res.state;
    state.config = res.config;
    renderSpotifyState();
    toast(cid ? "Client ID saved" : "Client ID cleared");
  } catch (e) {
    toast(e.message, true);
  }
}

let authPoll = null;
async function connectSpotify() {
  const cid = $("#set-client-id").value.trim();
  if (!cid) { toast("Paste your Spotify Client ID first", true); return; }
  try {
    // make sure the server has the client id before starting the flow
    const res = await api("/api/config", { method: "POST", body: JSON.stringify({ spotify_client_id: cid }) });
    state.sources = res.state;
  } catch (e) { toast(e.message, true); return; }
  try {
    const res = await api("/api/spotify/auth/start", { method: "POST", body: "{}" });
    if (!res.ok || !res.authorize_url) { toast(res.error || "Could not start Spotify authorization", true); return; }
    const w = window.open(res.authorize_url, "po-spotify-auth", "width=760,height=820");
    if (!w) { toast("Popup blocked — allow popups for this page, or open the Spotify page manually", true); }
    // wait for the callback page to postMessage, or poll the status
    if (authPoll) clearInterval(authPoll);
    let seen = Date.now();
    authPoll = setInterval(async () => {
      try {
        const st = await api("/api/spotify/auth/status");
        if (st.connected) {
          clearInterval(authPoll); authPoll = null;
          await loadAll();
          state.spotifyPlaylists = null;
          state.spotifyFolders = null;
          state.tree = {};
          toast("Spotify connected");
        } else if (Date.now() - seen > 180000) {
          clearInterval(authPoll); authPoll = null;
        }
      } catch (e) { /* keep polling */ }
    }, 1200);
  } catch (e) {
    toast(e.message, true);
  }
}

window.addEventListener("message", (ev) => {
  if (ev.data && ev.data.type === "po-spotify-auth") {
    loadAll().then(() => toast("Spotify connected"));
  }
});

async function disconnectSpotify() {
  try {
    await api("/api/spotify/auth/disconnect", { method: "POST", body: "{}" });
    state.sources = await api("/api/state");
    state.spotifyPlaylists = null;
    state.spotifyFolders = null;
    state.tree = {};
    renderSpotifyState();
    toast("Disconnected from Spotify");
  } catch (e) {
    toast(e.message, true);
  }
}

async function loadSpotifyPlaylists(force) {
  if (!force && state.spotifyPlaylists) return state.spotifyPlaylists;
  state.spotifyLoading = true;
  state.spotifyError = "";
  try {
    const res = await api("/api/spotify/playlists");
    state.spotifyPlaylists = res.playlists || [];
    state.spotifyError = res.error || "";
  } catch (e) {
    state.spotifyError = e.message;
    state.spotifyPlaylists = [];
  }
  state.spotifyLoading = false;
  return state.spotifyPlaylists;
}

/* ------------------------------------------------------------------ */
/* link modal */
/* ------------------------------------------------------------------ */

let linkState = {
  editingIndex: null,
  spotifyId: "",
  spotifyName: "",
  trackCount: null,
};

/* --- Spotify playlist picker: the user's real Spotify folders --- */

async function loadSpotifyFolders(force) {
  if (!force && state.spotifyFolders) return state.spotifyFolders;
  try {
    const res = await api("/api/spotify/folders" + (force ? "?refresh=1" : ""));
    state.spotifyFolders = res;
  } catch (e) {
    state.spotifyFolders = { ok: false, error: e.message, tree: [], pinned: [], summary: "" };
  }
  state.tree = state.tree || {};
  return state.spotifyFolders;
}

function playlistMeta(id) {
  return (state.spotifyPlaylists || []).find(p => p.id === id) || null;
}

/* count playlists in a folder node (deep) */
function folderCount(node) {
  let n = 0;
  for (const ch of node.children || []) n += ch.type === "folder" ? folderCount(ch) : 1;
  return n;
}

/* which folder ids are open: default expand the pinned ones and the folder that
   contains the selected playlist, everything else collapsed */
function ensureTreeOpen(tree) {
  state.tree = state.tree || {};
  if (Object.keys(state.tree).length) return;
  const open = (nodes, force) => {
    for (const n of nodes) {
      if (n.type === "folder") {
        if (force) state.tree[n.id] = true;
        open(n.children || [], force);
      }
    }
  };
  // expand pinned folders and the parents of pinned playlists
  const pinned = state.spotifyFolders && state.spotifyFolders.pinned || [];
  for (const uri of pinned) {
    if (uri.startsWith("spotify:folder:")) {
      const fid = uri.slice("spotify:folder:".length);
      state.tree[fid] = true;
      openChildrenOf(tree, fid);
    }
  }
  if (state.treeSelected) openParentsOf(tree, state.treeSelected);
}

function openChildrenOf(nodes, fid) {
  for (const n of nodes) {
    if (n.type === "folder") {
      if (n.id === fid) { state.tree[fid] = true; for (const c of n.children || []) if (c.type === "folder") state.tree[c.id] = true; }
      else openChildrenOf(n.children || [], fid);
    }
  }
}

function openParentsOf(nodes, playlistId) {
  for (const n of nodes) {
    if (n.type === "folder") {
      const has = (n.children || []).some(c => c.id === playlistId);
      if (has) state.tree[n.id] = true;
      openParentsOf(n.children || [], playlistId);
    }
  }
}

function treeHasPlaylist(node, q) {
  if (node.type !== "folder") return !q || (playlistMeta(node.id)?.name || node.id).toLowerCase().includes(q);
  return (node.children || []).some(c => c.type === "folder" ? treeHasPlaylist(c, q) : treeHasPlaylist(c, q));
}

function treePlaylistRow(id, pinned) {
  const meta = playlistMeta(id);
  const name = meta ? meta.name : id;
  const total = meta ? meta.total : null;
  const owner = meta ? meta.owner : "";
  const sel = id === linkState.spotifyId;
  return `<div class="sp-item${sel ? " sel" : ""}" role="option" data-sp-id="${esc(id)}" data-name="${esc(name)}" data-total="${total == null ? "" : total}">
      <span class="sp-ic">${pinned ? "📌" : "♪"}</span>
      <span class="sp-name" title="${esc(name)}">${esc(name)}</span>
      <span class="sp-meta">${owner ? esc(owner) + " · " : ""}${total == null ? "" : total + " tracks"}</span>
    </div>`;
}

/* render the Spotify playlist picker as a folder tree (or the filtered list) */
function renderSpotifyTree() {
  const box = $("#link-spotify-tree");
  if (!box) return;
  const folders = state.spotifyFolders;
  const q = ($("#link-spotify-filter").value || "").trim().toLowerCase();
  if (!folders) {
    box.innerHTML = `<div class="sp-empty">Loading your Spotify playlists…</div>`;
    return;
  }
  const pls = state.spotifyPlaylists || [];
  if (!pls.length && !(folders.tree || []).length) {
    box.innerHTML = `<div class="sp-empty">${folders.error ? esc(folders.error) : "No Spotify playlists loaded."}</div>`;
    return;
  }
  if (q) {
    // filtered: flat list of matching playlists (name / owner), folders too
    const matches = pls.filter(p => `${p.name} ${p.owner}`.toLowerCase().includes(q));
    box.innerHTML = matches.length
      ? matches.map(p => treePlaylistRow(p.id, false)).join("")
      : `<div class="sp-empty">No playlists match “${esc(q)}”.</div>`;
    wireTreeClicks();
    return;
  }

  ensureTreeOpen(folders.tree || []);
  const tree = folders.tree || [];
  const pinnedUris = folders.pinned || [];
  const pinnedFolders = new Set(pinnedUris.filter(u => u.startsWith("spotify:folder:")).map(u => u.slice(15)));
  const pinnedPlaylists = new Set(pinnedUris.filter(u => u.startsWith("spotify:playlist:")).map(u => u.slice(18)));
  const byId = {};
  const indexTree = nodes => { for (const n of nodes) { if (n.type === "folder") { byId[n.id] = n; indexTree(n.children || []); } } };
  indexTree(tree);
  const inFolder = new Set();
  const mark = nodes => { for (const n of nodes) { if (n.type === "playlist") inFolder.add(n.id); else mark(n.children || []); } };
  mark(tree);

  let html = "";

  // Pinned section: pinned folders + pinned playlists, in the rootlist order
  const pinnedTop = [];
  for (const uri of pinnedUris) {
    if (uri.startsWith("spotify:folder:")) {
      const f = byId[uri.slice(15)];
      if (f) pinnedTop.push({ type: "folder", node: f, pinned: true });
    } else if (uri.startsWith("spotify:playlist:")) {
      pinnedTop.push({ type: "playlist", id: uri.slice(18), pinned: true });
    }
  }
  if (pinnedTop.length) {
    html += `<div class="sp-section">📌 Pinned</div>`;
    for (const item of pinnedTop) {
      if (item.type === "playlist") {
        html += treePlaylistRow(item.id, true);
      } else {
        html += folderHtml(item.node, 0, false, new Set());
      }
    }
  }
  html += `<div class="sp-section">Your library</div>`;
  for (const node of tree) {
    if (node.type === "folder") {
      // skip folders already shown in Pinned
      if (pinnedTop.some(p => p.type === "folder" && p.node.id === node.id)) continue;
      html += folderHtml(node, 0, false, new Set());
    } else {
      html += treePlaylistRow(node.id, pinnedPlaylists.has(node.id));
    }
  }
  // any "my playlists" that are not in the folder tree at all (e.g. API-only)
  const orphans = pls.filter(p => !inFolder.has(p.id));
  if (orphans.length) {
    html += `<div class="sp-section">Other playlists (${orphans.length})</div>`;
    html += orphans.map(p => treePlaylistRow(p.id, pinnedPlaylists.has(p.id))).join("");
  }
  box.innerHTML = html;
  wireTreeClicks();
}

function folderHtml(node, depth, inPinned, pinnedFolders) {
  const open = !!state.tree[node.id];
  const count = folderCount(node);
  // inside the pinned copy, don't repeat the pinned child-folder expansion default
  let h = `<div class="sp-folder" data-folder-id="${esc(node.id)}" style="--depth:${depth}">
      <div class="sp-folder-head" data-toggle="${esc(node.id)}">
        <span class="sp-caret">${open ? "▾" : "▸"}</span>
        <span class="sp-folder-name">${esc(node.name)}</span>
        <span class="sp-meta">${count} playlist${count === 1 ? "" : "s"}</span>
      </div>`;
  if (open) {
    h += `<div class="sp-folder-children">`;
    for (const ch of node.children || []) {
      if (ch.type === "folder") h += folderHtml(ch, depth + 1, inPinned, pinnedFolders);
      else h += treePlaylistRow(ch.id, false);
    }
    h += `</div>`;
  }
  return h + `</div>`;
}

function wireTreeClicks() {
  const box = $("#link-spotify-tree");
  box.querySelectorAll("[data-toggle]").forEach(el => {
    el.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const fid = el.dataset.toggle;
      state.tree[fid] = !state.tree[fid];
      renderSpotifyTree();
    });
  });
  box.querySelectorAll(".sp-item").forEach(el => {
    el.addEventListener("click", () => {
      selectSpotifyPlaylist(el.dataset.spId, el.dataset.name, el.dataset.total);
    });
  });
}

function selectSpotifyPlaylist(id, name, total) {
  linkState.spotifyId = id;
  linkState.spotifyName = name || id;
  linkState.trackCount = total === "" || total == null ? null : Number(total);
  state.treeSelected = id;
  if (!$("#link-name").value.trim()) $("#link-name").value = linkState.spotifyName;
  renderSpotifyTree();
  setSpotifyStatus();
  updateLinkHint();
}

function openLinkModal(link) {
  linkState = { editingIndex: null, spotifyId: "", spotifyName: "", trackCount: null };
  state.tree = {};
  state.treeSelected = "";
  state.ttree = {};
  state.traktorSelected = "";
  const ov = state.overview;
  if (link) {
    const idx = ov.links.findIndex(l => linkKey(l) === linkKey(link));
    linkState.editingIndex = idx >= 0 ? idx : null;
    linkState.spotifyId = link.spotify.id || "";
    linkState.spotifyName = link.spotify.name || link.name || "";
    state.treeSelected = linkState.spotifyId;
    $("#link-name").value = link.name || "";
    $("#link-spotify-url").value = link.spotify.id ? `https://open.spotify.com/playlist/${link.spotify.id}` : "";
  } else {
    $("#link-name").value = "";
    $("#link-spotify-url").value = "";
  }
  $("#link-spotify-filter").value = "";
  $("#link-traktor-filter").value = "";
  renderTraktorOptions(link ? link.traktor.playlist : undefined);
  const box = $("#link-spotify-tree");
  box.innerHTML = `<div class="sp-empty">Loading your Spotify playlists…</div>`;
  // playlists + folder tree (both from the API / local Spotify desktop data)
  Promise.all([
    state.spotifyPlaylists ? Promise.resolve(state.spotifyPlaylists) : loadSpotifyPlaylists(),
    loadSpotifyFolders(false),
  ]).then(() => {
    renderSpotifyTree();
    setSpotifyStatus();
    updateLinkHint();
  });
  $("#link-overlay").hidden = false;
  document.body.style.overflow = "hidden";
  setSpotifyStatus();
  updateLinkHint();
}

async function loadPlaylistFromInput() {
  const raw = $("#link-spotify-url").value.trim();
  const id = parsePlaylistId(raw);
  const status = $("#link-spotify-status");
  if (!id) {
    status.className = "spotify-status err";
    status.textContent = "That does not look like a Spotify playlist link or id.";
    return;
  }
  status.className = "spotify-status";
  status.textContent = "Loading playlist from Spotify…";
  try {
    const res = await api("/api/spotify/playlist?id=" + encodeURIComponent(id));
    if (!res.ok) {
      status.className = "spotify-status err";
      status.textContent = res.error || "Could not load playlist";
      return;
    }
    // if it is not in the list (e.g. a public playlist not in "my playlists"), add it
    if (state.spotifyPlaylists && !state.spotifyPlaylists.some(p => p.id === res.id)) {
      state.spotifyPlaylists.push({ id: res.id, name: res.name || res.id, owner: res.owner || "", total: (res.tracks || []).length, image: res.image || "" });
    }
    selectSpotifyPlaylist(res.id, res.name || res.id, (res.tracks || []).length);
    if (!$("#link-name").value.trim()) $("#link-name").value = res.name || "";
    status.className = "spotify-status ok";
    status.textContent = `Loaded “${res.name}” — ${linkState.trackCount} tracks${res.source === "cache" ? " (cached)" : ""}`;
    updateLinkHint();
  } catch (e) {
    status.className = "spotify-status err";
    status.textContent = e.message;
  }
}

function setSpotifyStatus() {
  const status = $("#link-spotify-status");
  const st = state.sources && state.sources.spotify;
  if (state.spotifyLoading) {
    status.className = "spotify-status";
    status.textContent = "Loading your playlists…";
  } else if (state.spotifyError) {
    status.className = "spotify-status err";
    status.textContent = state.spotifyError + (st && !st.connected ? " — connect Spotify below, or paste a playlist link." : "");
  } else if (linkState.spotifyId) {
    status.className = "spotify-status ok";
    status.textContent = `Selected: ${linkState.spotifyName}` + (linkState.trackCount ? ` — ${linkState.trackCount} tracks` : "");
  } else if (state.spotifyPlaylists && state.spotifyPlaylists.length) {
    status.className = "spotify-status";
    const f = state.spotifyFolders;
    status.textContent = `${state.spotifyPlaylists.length} playlists` + (f && f.summary ? ` · ${f.summary}` : "") + " — pick one or paste a link";
  } else {
    status.className = "spotify-status warn";
    status.textContent = st && !st.connected ? "Connect Spotify below or paste a playlist link." : "No playlists found.";
  }
}

/* --- Traktor playlist picker: the collection.nml folder tree --- */

function traktorTreeFolderCount(node) {
  let n = 0;
  for (const ch of node.children || []) n += ch.type === "folder" ? traktorTreeFolderCount(ch) : 1;
  return n;
}

function traktorTreeHasPlaylist(node, q) {
  if (node.type !== "folder") return !q || (node.display || node.name || "").toLowerCase().includes(q);
  return (node.children || []).some(c => traktorTreeHasPlaylist(c, q));
}

function openTraktorFolderPaths(nodes, display, prefix) {
  // open the folders on the path to the selected playlist
  for (const n of nodes) {
    if (n.type !== "folder") continue;
    const path = prefix ? prefix + " / " + n.name : n.name;
    if (display && display.startsWith(path + " / ")) state.ttree[path] = true;
    openTraktorFolderPaths(n.children || [], display, path);
  }
}

function traktorPlaylistRow(p) {
  const sel = p.display === state.traktorSelected;
  return `<div class="sp-item${sel ? " sel" : ""}" role="option" data-tr-display="${esc(p.display)}" data-tr-name="${esc(p.name || p.display)}" data-tr-tracks="${p.tracks || 0}">
      <span class="sp-ic">♪</span>
      <span class="sp-name" title="${esc(p.display)}">${esc(p.name || p.display)}</span>
      <span class="sp-meta">${p.tracks || 0} tracks</span>
    </div>`;
}

function traktorFolderHtml(node, depth, path) {
  const open = !!state.ttree[path];
  const count = traktorTreeFolderCount(node);
  let h = `<div class="sp-folder" data-tr-folder="${esc(path)}" style="--depth:${depth}">
      <div class="sp-folder-head" data-tr-toggle="${esc(path)}">
        <span class="sp-caret">${open ? "▾" : "▸"}</span>
        <span class="sp-folder-name">${esc(node.name)}</span>
        <span class="sp-meta">${count} playlist${count === 1 ? "" : "s"}</span>
      </div>`;
  if (open) {
    h += `<div class="sp-folder-children">`;
    for (const ch of node.children || []) {
      if (ch.type === "folder") h += traktorFolderHtml(ch, depth + 1, path + " / " + ch.name);
      else h += traktorPlaylistRow(ch);
    }
    h += `</div>`;
  }
  return h + `</div>`;
}

function renderTraktorTree() {
  const box = $("#link-traktor-tree");
  if (!box) return;
  const tree = (state.sources && state.sources.traktor_tree) || [];
  const q = ($("#link-traktor-filter").value || "").trim().toLowerCase();
  if (!tree.length) {
    box.innerHTML = `<div class="sp-empty">No Traktor playlists loaded (check collection.nml in Settings).</div>`;
    return;
  }
  if (q) {
    const flat = (state.sources && state.sources.playlists) || [];
    const matches = flat.filter(p => p.display.toLowerCase().includes(q));
    box.innerHTML = matches.length
      ? matches.map(p => traktorPlaylistRow({ display: p.display, name: p.name, tracks: p.tracks })).join("")
      : `<div class="sp-empty">No playlists match “${esc(q)}”.</div>`;
  } else {
    const html = [];
    for (const node of tree) {
      if (node.type === "folder") html.push(traktorFolderHtml(node, 0, node.name));
      else html.push(traktorPlaylistRow(node));
    }
    box.innerHTML = html.join("");
  }
  box.querySelectorAll("[data-tr-toggle]").forEach(el => {
    el.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const path = el.dataset.trToggle;
      state.ttree[path] = !state.ttree[path];
      renderTraktorTree();
    });
  });
  box.querySelectorAll(".sp-item").forEach(el => {
    el.addEventListener("click", () => {
      state.traktorSelected = el.dataset.trDisplay;
      state.traktorName = el.dataset.trName;
      renderTraktorTree();
      updateLinkHint();
    });
  });
}

/* kept for the link dialog when it is opened editing an existing link */
function renderTraktorOptions(selected) {
  if (selected != null) {
    state.traktorSelected = selected;
    if (!state.ttree) state.ttree = {};
    openTraktorFolderPaths((state.sources && state.sources.traktor_tree) || [], selected, "");
  }
  renderTraktorTree();
}

function updateLinkHint() {
  const hint = $("#link-hint");
  const sp = linkState.spotifyId;
  const tr = state.traktorSelected || "";
  if (!sp) { hint.className = "link-hint warn"; hint.textContent = "Pick a Spotify playlist on the left."; return; }
  if (!tr) { hint.className = "link-hint warn"; hint.textContent = "Pick the Traktor playlist that should mirror it."; return; }
  hint.className = "link-hint";
  hint.textContent = `Compare “${linkState.spotifyName || sp}” (Spotify) against “${tr}” (Traktor).`;
}

async function saveLink() {
  const tr = state.traktorSelected || "";
  const spId = linkState.spotifyId || parsePlaylistId($("#link-spotify-url").value);
  if (!spId) { toast("Pick a Spotify playlist (or paste its link)", true); return; }
  if (!tr) { toast("Pick a Traktor playlist", true); return; }
  let name = $("#link-name").value.trim() || linkState.spotifyName || spId;
  const link = {
    name,
    spotify: { id: spId, name: linkState.spotifyName || "" },
    traktor: tr,
    replace_index: linkState.editingIndex != null ? linkState.editingIndex : undefined,
  };
  try {
    const res = await api("/api/links", { method: "POST", body: JSON.stringify({ link }) });
    state.overview = res.overview;
    closeLinkModal();
    render();
    toast("Linked “" + name + "”");
  } catch (e) {
    toast(e.message, true);
  }
}

function closeLinkModal() {
  $("#link-overlay").hidden = true;
  document.body.style.overflow = "";
}

async function deleteLink(link) {
  const key = linkKey(link);
  try {
    const res = await api("/api/links/delete", { method: "POST", body: JSON.stringify({ key }) });
    state.overview = res.overview;
    render();
    toast("Unlinked “" + link.name + "”");
  } catch (e) {
    toast(e.message, true);
  }
}

/* ------------------------------------------------------------------ */
/* settings */
/* ------------------------------------------------------------------ */

function renderSettings() {
  const st = state.sources;
  if (!st) return;
  $("#set-nml").value = st.traktor_nml || "";
  const status = $("#set-nml-status");
  if (st.traktor_error) {
    status.textContent = st.traktor_error;
    status.style.color = "var(--red)";
  } else {
    status.textContent = `${st.collection_tracks} tracks in collection · ${st.collection_missing} missing files on disk`;
    status.style.color = "var(--faint)";
  }
  renderCommandSettings();
  renderSpotifyState();
}

/* fill the command-template controls from state.sources (commands + active) */
function renderCommandSettings() {
  const st = state.sources || {};
  const templates = st.commands || [];
  const activeName = activeTemplateName();
  const sel = $("#cmd-template");
  if (sel) {
    sel.innerHTML = `<option value="">— choose a template —</option>` +
      templates.map(t => `<option value="${esc(t.name)}" ${t.name === activeName ? "selected" : ""}>${esc(t.name)}${t.name === activeName ? "  (active)" : ""}</option>`).join("");
    sel.value = activeName || "";
  }
  const nameInput = $("#cmd-name");
  const cmdInput = $("#set-command");
  const activeTpl = templates.find(t => t.name === activeName);
  if (nameInput && document.activeElement !== nameInput) nameInput.value = activeName || "";
  if (cmdInput && document.activeElement !== cmdInput) cmdInput.value = st.command || "";
  const hint = $("#cmd-active-hint");
  if (hint) {
    if (st.command) {
      hint.textContent = activeTpl ? `Active template: ${activeTpl.name} — ${st.command}`
        : `Active command (not saved as a template): ${st.command}`;
    } else if (templates.length) {
      hint.textContent = "No active template — pick one above and press Use.";
    } else {
      hint.textContent = "No command templates yet — fill in a name + command and press Save template.";
    }
  }
  renderRunTemplateSelect();
  const chosen = sel ? sel.value : "";
  const del = $("#btn-template-delete");
  if (del) del.disabled = !chosen;
  const use = $("#btn-template-use");
  if (use) use.disabled = !chosen;
}

function activeTemplateName() {
  return (state.sources && state.sources.active_command) || "";
}

function applyCommandState(res) {
  if (!res) return;
  if (res.state) state.sources = res.state;
  if (state.sources) {
    if (res.commands) state.sources.commands = res.commands;
    if (res.command !== undefined) state.sources.command = res.command;
    if (res.active !== undefined) state.sources.active_command = res.active;
  }
  renderCommandSettings();
  renderRunTemplateSelect();                        // keep the run panel's "Run with" in sync
  if (state.overview) renderCards(state.overview);   // refresh ▶ tooltips
}

/* save the name + command inputs as the active template */
async function saveCommand() {
  const name = ($("#cmd-name").value || "").trim();
  const cmd = ($("#set-command").value || "").trim();
  if (!name) {
    toast("Give the template a name first", true);
    $("#cmd-name").focus();
    return;
  }
  if (!cmd) { toast("Enter the command for this template", true); $("#set-command").focus(); return; }
  try {
    // upsert by name: an existing template with this name is updated, any
    // other name creates a new template; the saved one becomes active
    const res = await api("/api/commands/save", { method: "POST", body: JSON.stringify({
      name, command: cmd,
    }) });
    applyCommandState(res);
    toast(`Template “${name}” saved and active`);
  } catch (e) {
    toast(e.message, true);
  }
}

async function useCommandTemplate() {
  const name = $("#cmd-template").value;
  if (!name) return;
  try {
    const res = await api("/api/commands/activate", { method: "POST", body: JSON.stringify({ name }) });
    applyCommandState(res);
    toast(`Active template: ${name}`);
  } catch (e) {
    toast(e.message, true);
  }
}

async function deleteCommandTemplate() {
  const name = $("#cmd-template").value;
  if (!name) return;
  if (!confirm(`Delete command template “${name}”?`)) return;
  try {
    const res = await api("/api/commands/delete", { method: "POST", body: JSON.stringify({ name }) });
    applyCommandState(res);
    toast(`Template “${name}” deleted`);
  } catch (e) {
    toast(e.message, true);
  }
}

/* run-panel header picker: the template that ▶ Run will execute */
function renderRunTemplateSelect() {
  const wrap = $("#run-with-wrap");
  const sel = $("#run-template");
  if (!wrap || !sel) return;
  const templates = (state.sources && state.sources.commands) || [];
  const active = activeTemplateName();
  wrap.hidden = !templates.length;
  if (!templates.length) return;
  sel.innerHTML = templates.map(t =>
    `<option value="${esc(t.name)}" ${t.name === active ? "selected" : ""}>${esc(t.name)}</option>`).join("") +
    (active ? "" : `<option value="" selected>— no template —</option>`);
  sel.value = active || "";
}

async function activateRunTemplate(name) {
  if (!name || name === activeTemplateName()) return;
  try {
    const res = await api("/api/commands/activate", { method: "POST", body: JSON.stringify({ name }) });
    applyCommandState(res);
    toast(`Active template: ${name}`);
  } catch (e) {
    toast(e.message, true);
  }
}

/* ---- add a finished job's downloaded file to its Traktor playlist ---- */
let importPlanCache = new Map();      // jobId -> plan (refreshed when a job finishes)

async function refreshImportStrip(job) {
  const el = $("#run-import");
  if (!el) return;
  if (!job || job.status === "running" || job.status === "queued") {
    el.hidden = true;
    el.innerHTML = "";
    return;
  }
  let plan = importPlanCache.get(job.id);
  if (!plan && job.traktor_import) {
    // the server remembers the plan with the job (survives a page reload)
    plan = job.traktor_import;
    importPlanCache.set(job.id, plan);
  }
  if (!plan) {
    try {
      plan = await api("/api/traktor/import", { method: "POST", body: JSON.stringify({ job_id: job.id }) });
      importPlanCache.set(job.id, plan);
    } catch (e) { el.hidden = true; return; }
  }
  if (!plan || plan.error) {
    el.hidden = true;
    return;
  }
  // things to do: add the files to the playlist, and/or correct a collection
  // entry whose TITLE/ARTIST do not match the Spotify track yet
  const addFiles = [...(plan.added || []), ...(plan.present_in_collection || [])];
  const n = addFiles.length;
  const fix = (plan.metadata_to_fix || []);
  const already = (plan.already_in_playlist || []).length;
  const nFix = fix.filter(f => !plan.imported).length;
  el.hidden = !(n || nFix || (already && !plan.imported));
  if (el.hidden) return;
  if (!n && !nFix) {
    el.hidden = false;
    if (plan.imported) {
      el.innerHTML = `<span class="ri-ok">✓ Added to Traktor playlist <b>${esc(plan.traktor_playlist || "")}</b>` +
        (plan.added_count ? ` · new collection entries: ${plan.added_count}` : "") + `</span>`;
      return;
    }
    el.innerHTML = `<span class="ri-hint">Already in Traktor playlist <b>${esc(plan.traktor_playlist || "")}</b>.</span>`;
    return;
  }
  const files = [...addFiles, ...fix].map(f => f.path);
  const names = files.map(f => (f || "").replace(/^.*[\\/]/, "")).join(", ");
  let label = `＋ Add to Traktor: ${esc(plan.traktor_playlist || "")} (${n})`;
  if (!n) label = `＋ Fix Traktor entry (${nFix})`;
  else if (nFix) label = `＋ Add to Traktor: ${esc(plan.traktor_playlist || "")} (${n}) + fix ${nFix} entry`;
  el.innerHTML = `<span class="ri-text">Downloaded: <b>${esc(names)}</b></span>` +
    `<button class="btn primary small" id="btn-traktor-import" title="Add the downloaded file(s) to this playlist and correct the collection metadata in collection.nml (Traktor must be closed)">` +
    label + `</button>` +
    (plan.traktor_open ? `<span class="ri-warn">Traktor is open — close it first.</span>` : "") +
    `<span class="ri-hint">Edits collection.nml (backup first); shows up as matched after Refresh.</span>`;
  const btn = $("#btn-traktor-import");
  if (btn) btn.addEventListener("click", () => doTraktorImport(job, btn, plan, files));
}

/* ---- view tracks (detail) -> Missing tab: add / fix ALL to Traktor ---- */
let detailTraktorPlan = null;      // {key, plan} for the open detail view
let detailTraktorLoading = false;

async function loadDetailTraktorPlan(key) {
  const bar = $("#detail-traktor-bar");
  if (!bar) return;
  // cached for this key?
  if (detailTraktorPlan && detailTraktorPlan.key === key && detailTraktorPlan.plan) {
    renderDetailTraktorBar(key, detailTraktorPlan.plan);
    return;
  }
  bar.innerHTML = `<span class="ri-hint">Checking for files to add to Traktor…</span>`;
  try {
    const plan = await api("/api/traktor/import", { method: "POST", body: JSON.stringify({ playlist_id: key }) });
    detailTraktorPlan = { key, plan };
    if (!$("#detail-traktor-bar") || state.detail != null && linkKey(state.detail) !== key) return;
    renderDetailTraktorBar(key, plan);
  } catch (e) {
    bar.innerHTML = `<span class="ri-hint">Could not check Traktor import: ${esc(e.message)}</span>`;
  }
}

function renderDetailTraktorBar(key, plan) {
  const bar = $("#detail-traktor-bar");
  if (!bar || !plan) return;
  if (plan.error) {
    bar.innerHTML = `<span class="ri-hint">Traktor import: ${esc(plan.error)}</span>`;
    return;
  }
  const nAdd = plan.addable || 0;
  const nFix = plan.fixable || 0;
  const nAll = nAdd + nFix;
  if (!nAll) {
    bar.innerHTML = `<span class="ri-hint">No files on disk to add to Traktor` +
      (plan.traktor_open ? ` — <span class="ri-warn">Traktor is open; close it first.</span>` : "") + `.</span>`;
    return;
  }
  // per-row chips (done, adding, already, none)
  const byId = {};
  (plan.items || []).forEach(it => { byId[it.spotify_id] = it; });
  $$("#detail-body .miss-row[data-missing-id]").forEach(row => {
    const it = byId[row.dataset.missingId];
    let chip = row.querySelector(".traktor-chip");
    if (!chip) {
      chip = document.createElement("span");
      chip.className = "traktor-chip";
      const stateEl = row.querySelector(".miss-state");
      if (stateEl) row.insertBefore(chip, stateEl); else row.appendChild(chip);
    }
    if (!it || it.action === "none") { chip.hidden = true; chip.textContent = ""; chip.className = "traktor-chip"; return; }
    chip.hidden = false;
    if (it.action === "add") { chip.className = "traktor-chip add"; chip.textContent = "add to Traktor"; chip.title = "Add " + (it.files || []).map(f => f.split(/[\\/]/).pop()).join(", "); }
    else if (it.action === "fix") { chip.className = "traktor-chip fix"; chip.textContent = "fix metadata"; chip.title = "Correct the Traktor entry's title/artist"; }
    else { chip.className = "traktor-chip ok"; chip.textContent = "in Traktor"; chip.title = it.reason || ""; }
  });
  const label = nAdd && nFix ? `＋ Add/Fix all to Traktor (${nAll})` : nAdd ? `＋ Add all to Traktor (${nAdd})` : `＋ Fix all in Traktor (${nFix})`;
  bar.innerHTML = `<span class="ri-text">On disk for missing tracks: <b>${nAdd ? nAdd + " add" : ""}${nAdd && nFix ? " · " : ""}${nFix ? nFix + " fix" : ""}</b></span>` +
    `<button class="btn primary small" id="btn-traktor-import-all" title="Add every missing track whose file is on disk to the Traktor playlist (and fix wrong entry metadata) — one edit, one backup; Traktor must be closed">${label}</button>` +
    (plan.traktor_open ? `<span class="ri-warn">Traktor is open — close it first.</span>` : "") +
    `<span class="ri-hint">Adds to ${esc(plan.traktor_playlist || "")} · edits collection.nml (backup first).</span>`;
  const btn = $("#btn-traktor-import-all");
  if (btn) btn.addEventListener("click", () => doTraktorImportAll(key, btn));
}

async function doTraktorImportAll(key, btn) {
  const plan = detailTraktorPlan && detailTraktorPlan.key === key ? detailTraktorPlan.plan : null;
  if (!plan) return;
  if (plan.traktor_open) { toast("Close Traktor first — it rewrites collection.nml on exit", true); return; }
  btn.disabled = true;
  const items = (plan.items || []).filter(i => i.action === "add" || i.action === "fix")
    .map(i => ({ spotify_id: i.spotify_id, files: i.files }));
  try {
    const res = await api("/api/traktor/import", { method: "POST", body: JSON.stringify({ playlist_id: key, apply: true, items }) });
    if (!res.ok) { toast(res.error || "Could not import into Traktor", true); btn.disabled = false; return; }
    detailTraktorPlan = null;               // plan is stale now
    toast(`Traktor: ${res.added_to_playlist_count || 0} added to the playlist` +
      (res.fixed_metadata ? `, ${res.fixed_metadata} entry fixed` : "") +
      (res.backup ? ` (backup: ${res.backup.replace(/^.*[\\/]/, "")})` : ""));
    if (res.overview) { afterOverviewUpdate(res.overview); }
    // re-plan: the tracks should now be matched and gone from the missing list
    if (state.detail && linkKey(state.detail) === key) {
      loadDetailTraktorPlan(key);
    }
  } catch (e) {
    toast(e.message, true);
    if (btn.isConnected) btn.disabled = false;
  }
}

async function doTraktorImport(job, btn, plan, files) {
  if (plan.traktor_open) { toast("Close Traktor first — it rewrites collection.nml on exit", true); return; }
  btn.disabled = true;
  try {
    const res = await api("/api/traktor/import", { method: "POST", body: JSON.stringify({ job_id: job.id, apply: true, files }) });
    if (!res.ok) { toast(res.error || "Could not import into Traktor", true); btn.disabled = false; return; }
    importPlanCache.set(job.id, { ...res, imported: true });
    toast(`Added to Traktor playlist “${res.traktor_playlist}”` + (res.fixed_metadata ? ` · fixed ${res.fixed_metadata} entry` : "") + (res.backup ? ` (backup: ${res.backup.replace(/^.*[\\/]/, "")})` : ""));
    if (res.overview) { afterOverviewUpdate(res.overview); }
    renderRunPanel();
  } catch (e) {
    toast(e.message, true);
    if (btn.isConnected) btn.disabled = false;
  }
}

async function saveNml() {
  const nml = $("#set-nml").value.trim();
  try {
    const res = await api("/api/config", { method: "POST", body: JSON.stringify({ traktor_nml: nml }) });
    state.sources = res.state;
    state.config = res.config;
    renderSettings();
    await loadOverview();
    toast("Collection path saved");
  } catch (e) {
    toast(e.message, true);
  }
}

/* ------------------------------------------------------------------ */
/* folder picker */
/* ------------------------------------------------------------------ */

let browseMode = null;
let browsePath = "";

async function openBrowse(mode) {
  browseMode = mode;
  $("#browse-title").textContent = "Choose collection.nml";
  let start = "";
  if (state.sources.traktor_nml) {
    start = state.sources.traktor_nml.replace(/[\\/][^\\/]*$/, "");
  }
  $("#browse-overlay").hidden = false;
  document.body.style.overflow = "hidden";
  await browseTo(start);
}

async function browseTo(path) {
  try {
    const res = await api("/api/browse?path=" + encodeURIComponent(path || ""));
    browsePath = res.path || "";
    $("#browse-path").textContent = browsePath || "Drives";
    const list = $("#browse-files");
    let html = "";
    if (res.parent !== null && res.parent !== undefined && res.parent !== "") {
      html += `<div class="dir" data-path="${esc(res.parent)}"><span class="fa">↑</span> ..</div>`;
    }
    for (const d of res.dirs) {
      html += `<div class="dir" data-path="${esc(d.path)}"><span class="fa">${d.path.endsWith(":\\") ? "▣" : "▸"}</span> ${esc(d.name)}</div>`;
    }
    if (!res.dirs.length && res.path) {
      html += `<div class="hint" style="padding:8px">No sub-folders here.</div>`;
    }
    list.innerHTML = html;
    list.querySelectorAll(".dir").forEach(el => {
      el.addEventListener("click", () => browseTo(el.dataset.path));
    });
  } catch (e) {
    toast(e.message, true);
  }
}

function closeBrowse() {
  $("#browse-overlay").hidden = true;
  document.body.style.overflow = "";
}

async function chooseBrowse() {
  if (!browseMode) { closeBrowse(); return; }
  if (browseMode === "nml" && browsePath) {
    const joined = browsePath.replace(/[\\/]+$/, "") + (browsePath.includes("\\") ? "\\" : "/") + "collection.nml";
    $("#set-nml").value = joined.replace(/\\/g, "/");
    closeBrowse();
    await saveNml();
  } else {
    closeBrowse();
  }
}

/* ------------------------------------------------------------------ */
/* loading */
/* ------------------------------------------------------------------ */

async function loadSources() {
  state.sources = await api("/api/state");
  state.config = state.sources; // not used directly anymore
  renderSettings();
}

async function loadAll() {
  try {
    const [ov, st] = await Promise.all([api("/api/overview"), api("/api/state")]);
    state.overview = ov;
    state.sources = st;
    render();
    refreshJobs().then(() => {
      // a command may still be running (or queued) from before the reload
      const active = (state.jobs || []).find(j => j.status === "running" || j.status === "queued");
      if (active && !state.activeJob) state.activeJob = active.id;
      if (anyJobRunning()) startJobPoll();
      refreshMissingStates();
    });
  } catch (e) {
    toast(e.message, true);
  }
}

async function loadOverview() {
  state.overview = await api("/api/overview");
  pruneChecked();
  render();
}

/* drop checked ids that are no longer missing (e.g. after a refresh or link change) */
function pruneChecked() {
  if (!state.checked || !state.overview) return;
  for (const link of state.overview.links || []) {
    const key = linkKey(link);
    const set = state.checked[key];
    if (!set) continue;
    const valid = new Set((link.missing_rows || []).map(m => (m.spotify || {}).spotify_id).filter(Boolean));
    for (const id of [...set]) if (!valid.has(id)) set.delete(id);
  }
}

function applySortFromOverview() {
  const s = state.overview && state.overview.sort;
  if (s && s.key in SORTS) {
    state.sort.key = s.key;
    state.sort.dir = s.dir === "asc" ? "asc" : "desc";
  } else {
    state.sort = { key: "missing", dir: "desc" };
  }
}

function render() {
  if (!state.overview || !state.sources) return;
  if (!state._sortApplied) { applySortFromOverview(); state._sortApplied = true; }
  if (state.overview.missing_height != null) state.sources.missing_height = state.overview.missing_height;
  renderSummary(state.overview);
  renderToolbar(state.overview);
  renderCards(state.overview);
  renderSettings();
  if (state.overview.errors && state.overview.errors.length) {
    const msg = state.overview.errors.map(e => (e.link && e.link.name ? e.link.name + ": " : "") + e.error).join(" · ");
    toast("Some links failed: " + msg, true);
  }
}

async function refreshAll() {
  const btn = $("#btn-refresh");
  btn.disabled = true;
  try {
    const res = await api("/api/refresh", { method: "POST", body: "{}" });
    state.overview = res.overview;
    state.sources = await api("/api/state");
    render();
    toast("Reloaded collection and cached Spotify data");
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false;
  }
}

/* ------------------------------------------------------------------ */
/* wiring */
/* ------------------------------------------------------------------ */

function wire() {
  $("#btn-refresh").addEventListener("click", refreshAll);
  $("#btn-spotify-refresh").addEventListener("click", refreshAllSpotify);
  $("#btn-add").addEventListener("click", () => openLinkModal());

  // sort toolbar
  $("#sort-key").addEventListener("change", onSortKeyChange);
  $("#sort-dir").addEventListener("click", toggleSortDir);
  $("#miss-height").addEventListener("change", () => {
    setMissingHeight($("#miss-height").value);
  });

  // search / add-to-spotify modal
  $("#search-close").addEventListener("click", closeSearchModal);
  $("#search-cancel").addEventListener("click", closeSearchModal);
  $("#search-overlay").addEventListener("click", e => { if (e.target === $("#search-overlay")) closeSearchModal(); });
  $("#btn-search").addEventListener("click", doSearch);
  $("#search-query").addEventListener("keydown", e => { if (e.key === "Enter") doSearch(); });
  $("#search-add").addEventListener("click", addSelectedSearchResult);

  // merge modal
  $("#merge-close").addEventListener("click", closeMergeModal);
  $("#merge-cancel").addEventListener("click", closeMergeModal);
  $("#merge-overlay").addEventListener("click", e => { if (e.target === $("#merge-overlay")) closeMergeModal(); });
  $("#merge-filter").addEventListener("input", renderMergeList);

  $("#btn-save-client").addEventListener("click", saveClientId);
  $("#set-client-id").addEventListener("keydown", e => { if (e.key === "Enter") saveClientId(); });
  $("#btn-connect").addEventListener("click", connectSpotify);
  $("#btn-disconnect").addEventListener("click", disconnectSpotify);

  $("#link-close").addEventListener("click", closeLinkModal);
  $("#link-cancel").addEventListener("click", closeLinkModal);
  $("#link-save").addEventListener("click", saveLink);
  $("#link-overlay").addEventListener("click", e => { if (e.target === $("#link-overlay")) closeLinkModal(); });

  $("#link-spotify-filter").addEventListener("input", () => {
    if (state.spotifyFolders) renderSpotifyTree();
  });
  $("#link-traktor-filter").addEventListener("input", () => {
    renderTraktorTree();
  });
  $("#link-spotify-url").addEventListener("keydown", e => { if (e.key === "Enter") loadPlaylistFromInput(); });
  $("#btn-load-playlist").addEventListener("click", loadPlaylistFromInput);
  $("#btn-reload-playlists").addEventListener("click", async () => {
    state.spotifyPlaylists = null;
    state.spotifyFolders = null;
    state.tree = {};
    await Promise.all([loadSpotifyPlaylists(true), loadSpotifyFolders(true)]);
    renderSpotifyTree();
  });

  $("#detail-close").addEventListener("click", closeDetail);
  $("#detail-overlay").addEventListener("click", e => { if (e.target === $("#detail-overlay")) closeDetail(); });
  $$("#detail-tabs .tab").forEach(t => t.addEventListener("click", () => {
    setDetailTab(t.dataset.tab);
    renderDetailTab(t.dataset.tab);
  }));

  $("#btn-save-settings").addEventListener("click", () => { saveNml(); saveClientId(); saveCommand(); });
  $("#set-nml").addEventListener("keydown", e => { if (e.key === "Enter") saveNml(); });
  $("#btn-save-command").addEventListener("click", saveCommand);
  $("#set-command").addEventListener("keydown", e => { if (e.key === "Enter") saveCommand(); });
  $("#cmd-name").addEventListener("keydown", e => { if (e.key === "Enter") saveCommand(); });
  $("#cmd-template").addEventListener("change", () => {
    const name = $("#cmd-template").value;
    const tpl = ((state.sources && state.sources.commands) || []).find(t => t.name === name);
    if (tpl) {
      $("#cmd-name").value = tpl.name;
      $("#set-command").value = tpl.command;
    }
    const del = $("#btn-template-delete");
    if (del) del.disabled = !name;
    const use = $("#btn-template-use");
    if (use) use.disabled = !name;
  });
  $("#btn-template-use").addEventListener("click", useCommandTemplate);
  $("#btn-template-delete").addEventListener("click", deleteCommandTemplate);
  $("#run-template").addEventListener("change", () => {
    activateRunTemplate($("#run-template").value);
  });

  // command output panel
  $("#btn-output").addEventListener("click", () => {
    if (!$("#run-panel").hidden) { closeRunPanel(); return; }
    openRunPanel(state.activeJob);
  });
  $("#run-clear").addEventListener("click", closeRunPanel);
  $("#run-job-select").addEventListener("change", () => {
    state.activeJob = $("#run-job-select").value;
    renderRunPanel();
    startJobPoll();
  });

  $$("[data-browse]").forEach(b => b.addEventListener("click", () => openBrowse(b.dataset.browse)));
  $("#browse-close").addEventListener("click", closeBrowse);
  $("#browse-cancel").addEventListener("click", closeBrowse);
  $("#browse-choose").addEventListener("click", chooseBrowse);
  $("#browse-overlay").addEventListener("click", e => { if (e.target === $("#browse-overlay")) closeBrowse(); });

  document.addEventListener("keydown", e => {
    if (e.key === "Escape") {
      if (!$("#browse-overlay").hidden) closeBrowse();
      else if (!$("#link-overlay").hidden) closeLinkModal();
      else if (!$("#search-overlay").hidden) closeSearchModal();
      else if (!$("#merge-overlay").hidden) closeMergeModal();
      else if (!$("#detail-overlay").hidden) closeDetail();
    }
  });
}

wire();
loadAll();
