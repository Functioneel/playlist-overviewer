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
  folderFilter: "",     // "" = all folders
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
  folder:      { label: "Folder",          def: "asc",  get: l => (l.folder || "").toLowerCase() },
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

/* thumbnail + title/artist row for a missing Spotify track */
function missingRow(m, openKey) {
  const sp = m.spotify || {};
  const img = sp.image || "";
  const thumb = img
    ? `<img class="miss-thumb" src="${esc(img)}" alt="" loading="lazy" onerror="this.style.visibility='hidden'">`
    : `<span class="miss-thumb ph" aria-hidden="true"></span>`;
  return `<div class="miss-row" title="${esc(sp.artist || "")} – ${esc(sp.title || "")}" ${openKey ? `data-open="${esc(openKey)}"` : ""}>
      ${thumb}
      <div class="miss-text">
        <div class="miss-title">${esc(sp.title || "")}</div>
        <div class="miss-artist">${esc(sp.artist || "")}</div>
      </div>
    </div>`;
}

/* the small overview of the missing tracks: a list with thumbnails */
function previewMissing(l, limit = 8) {
  if (!l.missing_rows.length) return "";
  const shown = l.missing_rows.slice(0, limit);
  const key = linkKey(l);
  const rows = shown.map(m => missingRow(m, key)).join("");
  const rest = l.missing_rows.length - shown.length;
  const more = rest > 0
    ? `<button class="miss-more" data-open="${esc(key)}">+${rest} more missing…</button>`
    : "";
  return `<div class="card-missing-preview">
      <div class="cm-title">Missing from Traktor (${l.missing})</div>
      <div class="miss-list">${rows}</div>
      ${more}
    </div>`;
}

/* ---- sort / folder / own-order toolbar ---- */

function sortedLinks(ov) {
  const key = state.sort.key in SORTS ? state.sort.key : "missing";
  const dir = state.sort.dir === "asc" ? 1 : -1;
  let links = ov.links.slice();
  if (state.folderFilter) {
    links = links.filter(l => (l.folder || "") === state.folderFilter);
  }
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
  dirBtn.disabled = own ? false : false;
  dirBtn.title = "Sort direction (currently " + (state.sort.dir === "asc" ? "ascending" : "descending") + ")";
  $("#own-order-hint").hidden = !own;

  const folderSel = $("#folder-filter");
  const folders = ov.folders || [];
  const counts = {};
  (ov.links || []).forEach(l => { const f = l.folder || ""; counts[f] = (counts[f] || 0) + 1; });
  let opts = `<option value="">All folders (${ov.links.length})</option>`;
  opts += folders.map(f => `<option value="${esc(f)}" ${f === state.folderFilter ? "selected" : ""}>${esc(f)} (${counts[f] || 0})</option>`).join("");
  if (state.folderFilter && !folders.includes(state.folderFilter)) state.folderFilter = "";
  folderSel.innerHTML = opts;
  folderSel.value = state.folderFilter;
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
  // look at the visible (folder-filtered) list when moving in own order
  const visible = (state.folderFilter ? sortedLinks(ov) : sortedLinks(ov));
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
  if (!sorted.length) {
    cards.innerHTML = `<div class="empty"><h3>No playlists in this folder</h3><p>Nothing is linked in the selected folder.</p></div>`;
    return;
  }
  cards.innerHTML = sorted.map((l, i) => {
    const key = linkKey(l);
    const topClass = i === 0 && l.missing > 0 && state.sort.key === "missing" ? " top" : "";
    const spWarn = l.spotify.exists ? "" : `<span class="chip warn">Spotify data not loaded</span>`;
    const trWarn = l.traktor.exists ? "" : `<span class="chip warn">Traktor playlist not found</span>`;
    const spErr = l.spotify.error ? `<div class="hint" style="color:var(--amber);margin-top:4px">${esc(l.spotify.error)}</div>` : "";
    const folderChip = l.folder ? `<span class="chip folder" title="Folder">📁 ${esc(l.folder)}</span>` : "";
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
            <h3>${esc(l.name)} ${folderChip}</h3>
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
          ${l.ignored_count ? `<div class="metric"><div class="mk">Ignored</div><div class="mv" style="color:var(--faint)">${l.ignored_count}</div></div>` : ""}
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
    if (!link.missing_rows.length) {
      body.innerHTML = `<div class="empty" style="padding:30px"><h3>Nothing missing 🎉</h3><p>Every Spotify track in this playlist is in the linked Traktor playlist.</p></div>`;
      return;
    }
    body.innerHTML = `<div class="miss-list detail-miss-list">` +
      link.missing_rows.map(m => {
        const sp = m.spotify || {};
        return `<div class="miss-row static">
          ${spThumb(sp, "miss-thumb")}
          <div class="miss-text">
            <div class="miss-title">${esc(sp.title)}</div>
            <div class="miss-artist">${esc(sp.artist || "")}${sp.album ? ` · ${esc(sp.album)}` : ""}</div>
          </div>
          <div class="miss-num">#${m.index}</div>
        </div>`;
      }).join("") + `</div>`;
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
        <td>${m.manual ? `<span class="chip sp" title="Merged manually — remove in the extra tab">merged</span>` : `<span class="score-pill ${scoreClass(m.score)}">${m.score.toFixed(2)}</span>`}</td>
      </tr>`).join("") + `</tbody></table>`;
  } else {
    const extras = link.extra_rows || [];
    const ignored = link.ignored_rows || [];
    if (!extras.length && !ignored.length) {
      body.innerHTML = `<div class="empty" style="padding:30px"><h3>No extra tracks</h3><p>The Traktor playlist has no tracks beyond the Spotify playlist.</p></div>`;
      return;
    }
    body.innerHTML = `<table class="tbl"><thead><tr><th>#</th><th>Traktor track</th><th>File</th><th>On disk</th><th>Actions</th></tr></thead><tbody>` +
      extras.map((e, i) => `<tr data-extra-key="${esc(e.key)}">
        <td class="num">${i + 1}</td>
        <td><div class="t-title">${esc(e.title)}</div><div class="t-artist">${esc(e.artist || "")}</div></td>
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

async function doMergeExtra(link, traktorKey, spotifyId) {
  try {
    const res = await api("/api/extras/merge", { method: "POST", body: JSON.stringify({
      playlist_id: linkKey(link), traktor_key: traktorKey, spotify_id: spotifyId,
    }) });
    afterOverviewUpdate(res.overview);
    toast(spotifyId ? "Merged with Spotify track" : "Merge removed");
  } catch (e) { toast(e.message, true); }
}

/* refresh the overview after a mutation and keep the open detail view alive */
function afterOverviewUpdate(ov) {
  state.overview = ov;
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
    <div class="stat"><div class="k">Missing</div><div class="v" style="color:var(--red)">${link.missing}</div></div>
    <div class="stat"><div class="k">Extra in Traktor</div><div class="v">${link.extra_count}${link.ignored_count ? ` <small style="font-size:11px;color:var(--faint)">+${link.ignored_count} ignored</small>` : ""}</div></div>`;
}

function closeDetail() {
  $("#detail-overlay").hidden = true;
  document.body.style.overflow = "";
  state.detail = null;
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
/* folders                                                             */
/* ------------------------------------------------------------------ */

function renderFolderList() {
  const ov = state.overview;
  const folders = (ov && ov.folders) || [];
  const counts = {};
  ((ov && ov.links) || []).forEach(l => { const f = l.folder || ""; counts[f] = (counts[f] || 0) + 1; });
  const box = $("#folder-list");
  if (!folders.length) {
    box.innerHTML = `<div class="hint" style="padding:4px 0 8px">No folders yet. Add one below, then assign it to a link in “Edit link”.</div>`;
    return;
  }
  box.innerHTML = folders.map(f => `
    <div class="folder-row" data-folder="${esc(f)}">
      <span class="folder-name">📁 ${esc(f)}</span>
      <span class="folder-count">${counts[f] || 0} linked</span>
      <input type="text" class="folder-rename" value="${esc(f)}" placeholder="rename…">
      <button class="btn ghost small" data-folder-act="rename">Rename</button>
      <button class="btn ghost small danger" data-folder-act="delete">Delete</button>
    </div>`).join("");
  box.querySelectorAll("[data-folder-act]").forEach(btn => {
    btn.addEventListener("click", async () => {
      const row = btn.closest(".folder-row");
      const f = row.dataset.folder;
      const act = btn.dataset.folderAct;
      try {
        let res;
        if (act === "rename") {
          const newName = row.querySelector(".folder-rename").value.trim();
          if (!newName || newName === f) return;
          res = await api("/api/folders/rename", { method: "POST", body: JSON.stringify({ old: f, new: newName }) });
        } else {
          if (!confirm(`Delete folder “${f}”? Playlists in it stay linked and move to the root list.`)) return;
          res = await api("/api/folders/rename", { method: "POST", body: JSON.stringify({ old: f, new: "" }) });
        }
        if (state.folderFilter === f && act === "delete") state.folderFilter = "";
        afterOverviewUpdate(res.overview);
        renderFolderList();
        toast(act === "rename" ? "Folder renamed" : "Folder deleted");
      } catch (e) { toast(e.message, true); }
    });
  });
}

async function addFolderFromManager() {
  const input = $("#folder-new");
  const name = input.value.trim();
  if (!name) return;
  try {
    const res = await api("/api/folders", { method: "POST", body: JSON.stringify({
      folders: [...((state.overview && state.overview.folders) || []), name],
    }) });
    input.value = "";
    afterOverviewUpdate(res.overview);
    renderFolderList();
    toast("Folder “" + name + "” added");
  } catch (e) { toast(e.message, true); }
}

function openFolderManager() {
  renderFolderList();
  $("#folder-new").value = "";
  $("#folder-overlay").hidden = false;
  document.body.style.overflow = "hidden";
}

function closeFolderManager() {
  $("#folder-overlay").hidden = true;
  document.body.style.overflow = "";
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

function renderLinkFolderOptions(selected) {
  const ov = state.overview || {};
  const folders = ov.folders || [];
  const sel = $("#link-folder");
  sel.innerHTML = `<option value="">(no folder)</option>` +
    folders.map(f => `<option value="${esc(f)}" ${f === selected ? "selected" : ""}>${esc(f)}</option>`).join("");
  sel.value = selected || "";
  $("#link-folder-new").value = "";
}

function openLinkModal(link) {
  linkState = { editingIndex: null, spotifyId: "", spotifyName: "", trackCount: null };
  const ov = state.overview;
  if (link) {
    const idx = ov.links.findIndex(l => linkKey(l) === linkKey(link));
    linkState.editingIndex = idx >= 0 ? idx : null;
    linkState.spotifyId = link.spotify.id || "";
    linkState.spotifyName = link.spotify.name || link.name || "";
    $("#link-name").value = link.name || "";
    $("#link-spotify-url").value = link.spotify.id ? `https://open.spotify.com/playlist/${link.spotify.id}` : "";
    renderLinkFolderOptions(link.folder || "");
    renderTraktorOptions(link.traktor.playlist);
  } else {
    $("#link-name").value = "";
    $("#link-spotify-url").value = "";
    renderLinkFolderOptions(state.folderFilter || "");
    renderTraktorOptions();
  }
  $("#link-spotify-filter").value = "";
  $("#link-traktor-filter").value = "";

  // fill the Spotify list from the API (cached per session)
  const list = $("#link-spotify");
  if (state.spotifyPlaylists) {
    renderSpotifyOptions();
  } else {
    list.innerHTML = `<option disabled>Loading your Spotify playlists…</option>`;
    loadSpotifyPlaylists().then(() => renderSpotifyOptionsModal());
  }
  renderTraktorOptions();
  $("#link-overlay").hidden = false;
  document.body.style.overflow = "hidden";
  setSpotifyStatus();
  updateLinkHint();
}

function spotifyListHtml(filter, selectedId) {
  const pls = state.spotifyPlaylists || [];
  const q = (filter || "").trim().toLowerCase();
  const filtered = pls.filter(p => !q || (p.name || "").toLowerCase().includes(q) || (p.owner || "").toLowerCase().includes(q));
  if (!pls.length) return `<option disabled>No Spotify playlists loaded</option>`;
  if (!filtered.length) return `<option disabled>No match for “${esc(q)}”</option>`;
  return filtered.map(p =>
    `<option value="${esc(p.id)}" data-name="${esc(p.name)}" data-total="${p.total || 0}" ${p.id === selectedId ? "selected" : ""}>${esc(p.name)}${p.owner ? " — " + esc(p.owner) : ""} (${p.total || 0})</option>`
  ).join("");
}

function renderSpotifyOptions() {
  const sel = $("#link-spotify");
  sel.innerHTML = spotifyListHtml($("#link-spotify-filter").value, linkState.spotifyId);
  if (linkState.spotifyId && state.spotifyPlaylists && state.spotifyPlaylists.some(p => p.id === linkState.spotifyId)) {
    sel.value = linkState.spotifyId;
  }
  if (sel.value) {
    const opt = sel.options[sel.selectedIndex];
    linkState.spotifyId = sel.value;
    linkState.spotifyName = opt.dataset.name || opt.textContent;
    linkState.trackCount = Number(opt.dataset.total || 0);
  }
  setSpotifyStatus();
}

function renderSpotifyOptionsModal() {
  renderSpotifyOptions();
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
    linkState.spotifyId = res.id;
    linkState.spotifyName = res.name || res.id;
    linkState.trackCount = (res.tracks || []).length;
    // if it is not in the list (e.g. a public playlist not in "my playlists"), add it
    if (state.spotifyPlaylists && !state.spotifyPlaylists.some(p => p.id === res.id)) {
      state.spotifyPlaylists.push({ id: res.id, name: res.name || res.id, owner: res.owner || "", total: linkState.trackCount, image: res.image || "" });
    }
    renderSpotifyOptions();
    if (state.spotifyPlaylists) $("#link-spotify").value = res.id;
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
    status.textContent = `${state.spotifyPlaylists.length} playlists loaded — pick one or paste a link`;
  } else {
    status.className = "spotify-status warn";
    status.textContent = st && !st.connected ? "Connect Spotify below or paste a playlist link." : "No playlists found.";
  }
}

function renderTraktorOptions(selected) {
  const pls = (state.sources && state.sources.playlists) || [];
  const filter = ($("#link-traktor-filter").value || "").trim().toLowerCase();
  const sel = $("#link-traktor");
  const prev = selected != null ? selected : sel.value;
  const opts = pls.filter(p => !filter || p.display.toLowerCase().includes(filter));
  sel.innerHTML = opts.map(p =>
    `<option value="${esc(p.display)}" ${p.display === prev ? "selected" : ""}>${esc(p.display)}  —  ${p.tracks} tracks</option>`).join("");
  if (prev && opts.some(p => p.display === prev)) sel.value = prev;
}

function updateLinkHint() {
  const hint = $("#link-hint");
  const sp = linkState.spotifyId;
  const tr = $("#link-traktor").value;
  if (!sp) { hint.className = "link-hint warn"; hint.textContent = "Pick a Spotify playlist on the left."; return; }
  if (!tr) { hint.className = "link-hint warn"; hint.textContent = "Pick the Traktor playlist that should mirror it."; return; }
  hint.className = "link-hint";
  hint.textContent = `Compare “${linkState.spotifyName || sp}” (Spotify) against “${tr}” (Traktor).`;
}

async function saveLink() {
  const tr = $("#link-traktor").value;
  const spId = linkState.spotifyId || parsePlaylistId($("#link-spotify-url").value);
  if (!spId) { toast("Pick a Spotify playlist (or paste its link)", true); return; }
  if (!tr) { toast("Pick a Traktor playlist", true); return; }
  let name = $("#link-name").value.trim() || linkState.spotifyName || spId;
  const newFolder = $("#link-folder-new").value.trim();
  const folder = newFolder || $("#link-folder").value || "";
  const link = {
    name,
    spotify: { id: spId, name: linkState.spotifyName || "" },
    traktor: tr,
    folder,
    replace_index: linkState.editingIndex != null ? linkState.editingIndex : undefined,
  };
  try {
    const res = await api("/api/links", { method: "POST", body: JSON.stringify({ link }) });
    state.overview = res.overview;
    closeLinkModal();
    render();
    toast("Linked “" + name + "”" + (folder ? " in " + folder : ""));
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
  renderSpotifyState();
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
  } catch (e) {
    toast(e.message, true);
  }
}

async function loadOverview() {
  state.overview = await api("/api/overview");
  render();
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

  // sort + folder toolbar
  $("#sort-key").addEventListener("change", onSortKeyChange);
  $("#sort-dir").addEventListener("click", toggleSortDir);
  $("#folder-filter").addEventListener("change", () => {
    state.folderFilter = $("#folder-filter").value;
    if (state.overview) renderCards(state.overview);
  });
  $("#btn-manage-folders").addEventListener("click", openFolderManager);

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

  // folder manager modal
  $("#folder-close").addEventListener("click", closeFolderManager);
  $("#folder-cancel").addEventListener("click", closeFolderManager);
  $("#folder-overlay").addEventListener("click", e => { if (e.target === $("#folder-overlay")) closeFolderManager(); });
  $("#btn-folder-add").addEventListener("click", addFolderFromManager);
  $("#folder-new").addEventListener("keydown", e => { if (e.key === "Enter") addFolderFromManager(); });

  $("#btn-save-client").addEventListener("click", saveClientId);
  $("#set-client-id").addEventListener("keydown", e => { if (e.key === "Enter") saveClientId(); });
  $("#btn-connect").addEventListener("click", connectSpotify);
  $("#btn-disconnect").addEventListener("click", disconnectSpotify);

  $("#link-close").addEventListener("click", closeLinkModal);
  $("#link-cancel").addEventListener("click", closeLinkModal);
  $("#link-save").addEventListener("click", saveLink);
  $("#link-overlay").addEventListener("click", e => { if (e.target === $("#link-overlay")) closeLinkModal(); });

  $("#link-spotify").addEventListener("change", () => {
    const sel = $("#link-spotify");
    const opt = sel.options[sel.selectedIndex];
    if (!opt) return;
    linkState.spotifyId = opt.value;
    linkState.spotifyName = opt.dataset.name || opt.textContent;
    linkState.trackCount = Number(opt.dataset.total || 0);
    if (!$("#link-name").value.trim()) $("#link-name").value = linkState.spotifyName;
    setSpotifyStatus();
    updateLinkHint();
  });
  $("#link-spotify-filter").addEventListener("input", () => {
    renderSpotifyOptions();
  });
  $("#link-traktor").addEventListener("change", updateLinkHint);
  $("#link-traktor-filter").addEventListener("input", () => {
    const current = $("#link-traktor").value;
    renderTraktorOptions(current);
  });
  $("#link-traktor").addEventListener("change", updateLinkHint);
  $("#link-spotify-url").addEventListener("keydown", e => { if (e.key === "Enter") loadPlaylistFromInput(); });
  $("#btn-load-playlist").addEventListener("click", loadPlaylistFromInput);
  $("#btn-reload-playlists").addEventListener("click", async () => {
    state.spotifyPlaylists = null;
    await loadSpotifyPlaylists(true);
    renderSpotifyOptions();
  });

  $("#detail-close").addEventListener("click", closeDetail);
  $("#detail-overlay").addEventListener("click", e => { if (e.target === $("#detail-overlay")) closeDetail(); });
  $$("#detail-tabs .tab").forEach(t => t.addEventListener("click", () => {
    setDetailTab(t.dataset.tab);
    renderDetailTab(t.dataset.tab);
  }));

  $("#btn-save-settings").addEventListener("click", () => { saveNml(); saveClientId(); });
  $("#set-nml").addEventListener("keydown", e => { if (e.key === "Enter") saveNml(); });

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
      else if (!$("#folder-overlay").hidden) closeFolderManager();
      else if (!$("#detail-overlay").hidden) closeDetail();
    }
  });
}

wire();
loadAll();
