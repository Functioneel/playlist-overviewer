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

function previewMissing(l) {
  if (!l.missing_rows.length) return "";
  const shown = l.missing_rows.slice(0, 6);
  const chips = shown.map(m =>
    `<span class="track-chip" title="${esc(m.spotify.artist)} – ${esc(m.spotify.title)}"><b>${esc(m.spotify.artist)}</b> – ${esc(m.spotify.title)}</span>`
  ).join("");
  const more = l.missing_rows.length > shown.length
    ? `<span class="track-chip more" data-open="${esc(linkKey(l))}">+${l.missing_rows.length - shown.length} more…</span>`
    : "";
  return `<div class="card-missing-preview">
      <div class="cm-title">Missing from Traktor (${l.missing})</div>
      <div class="track-chips">${chips}${more}</div>
    </div>`;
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
  const sorted = ov.links.slice().sort((a, b) => b.missing - a.missing || b.total - a.total);
  cards.innerHTML = sorted.map((l, i) => {
    const key = linkKey(l);
    const topClass = i === 0 && l.missing > 0 ? " top" : "";
    const spWarn = l.spotify.exists ? "" : `<span class="chip warn">Spotify data not loaded</span>`;
    const trWarn = l.traktor.exists ? "" : `<span class="chip warn">Traktor playlist not found</span>`;
    const spErr = l.spotify.error ? `<div class="hint" style="color:var(--amber);margin-top:4px">${esc(l.spotify.error)}</div>` : "";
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
    });
  });
  cards.querySelectorAll("[data-open]").forEach(el => {
    el.addEventListener("click", () => {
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
  $("#detail-stats").innerHTML = `
    <div class="stat"><div class="k">Coverage</div><div class="v" style="color:${pctColor(link) === "green" ? "var(--green)" : pctColor(link) === "amber" ? "var(--amber)" : "var(--red)"}">${pct(link.coverage)}</div></div>
    <div class="stat"><div class="k">In Traktor</div><div class="v" style="color:var(--green)">${link.matched}</div></div>
    <div class="stat"><div class="k">Missing</div><div class="v" style="color:var(--red)">${link.missing}</div></div>
    <div class="stat"><div class="k">Extra in Traktor</div><div class="v">${link.extra_count}</div></div>`;
  $("#cnt-missing").textContent = link.missing;
  $("#cnt-matched").textContent = link.matched;
  $("#cnt-extra").textContent = link.extra_count;
  $("#detail-overlay").hidden = false;
  document.body.style.overflow = "hidden";
  renderDetailTab("missing");
  setDetailTab("missing");
}

function setDetailTab(name) {
  $$("#detail-tabs .tab").forEach(t => t.classList.toggle("active", t.dataset.tab === name));
}

function renderDetailTab(name) {
  const link = state.detail;
  if (!link) return;
  const body = $("#detail-body");
  if (name === "missing") {
    if (!link.missing_rows.length) {
      body.innerHTML = `<div class="empty" style="padding:30px"><h3>Nothing missing 🎉</h3><p>Every Spotify track in this playlist is in the linked Traktor playlist.</p></div>`;
      return;
    }
    body.innerHTML = `<table class="tbl"><thead><tr><th>#</th><th>Spotify track</th><th>Artist</th><th>Album</th></tr></thead><tbody>` +
      link.missing_rows.map(m => `<tr>
        <td class="num">${m.index}</td>
        <td><div class="t-title">${esc(m.spotify.title)}</div></td>
        <td><div class="t-artist">${esc(m.spotify.artist || "—")}</div></td>
        <td><div class="t-artist">${esc(m.spotify.album || "—")}</div></td>
      </tr>`).join("") + `</tbody></table>`;
  } else if (name === "matched") {
    if (!link.matched_rows.length) {
      body.innerHTML = `<div class="empty" style="padding:30px"><h3>No matches</h3><p>Nothing from the Spotify playlist matched a Traktor track.</p></div>`;
      return;
    }
    body.innerHTML = `<table class="tbl"><thead><tr><th>#</th><th>Spotify track</th><th>Traktor track</th><th>File</th><th>Score</th></tr></thead><tbody>` +
      link.matched_rows.map(m => `<tr>
        <td class="num">${m.index}</td>
        <td><div class="t-title">${esc(m.spotify.title)}</div><div class="t-artist">${esc(m.spotify.artist || "")}</div></td>
        <td><div class="t-title">${esc(m.traktor.title)}</div><div class="t-artist">${esc(m.traktor.artist || "")}</div></td>
        <td><div class="t-path" title="${esc(m.traktor.path)}">${esc(shortPath(m.traktor.path, 42))} ${m.traktor.exists ? "" : `<span class="chip err">file missing</span>`}</div></td>
        <td><span class="score-pill ${scoreClass(m.score)}">${m.score.toFixed(2)}</span></td>
      </tr>`).join("") + `</tbody></table>`;
  } else {
    if (!link.extra_rows.length) {
      body.innerHTML = `<div class="empty" style="padding:30px"><h3>No extra tracks</h3><p>The Traktor playlist has no tracks beyond the Spotify playlist.</p></div>`;
      return;
    }
    body.innerHTML = `<table class="tbl"><thead><tr><th>#</th><th>Traktor track</th><th>File</th><th>On disk</th></tr></thead><tbody>` +
      link.extra_rows.map((e, i) => `<tr>
        <td class="num">${i + 1}</td>
        <td><div class="t-title">${esc(e.title)}</div><div class="t-artist">${esc(e.artist || "")}</div></td>
        <td><div class="t-path" title="${esc(e.path)}">${esc(shortPath(e.path, 46))}</div></td>
        <td>${e.exists ? `<span class="chip sp">present</span>` : `<span class="chip err">missing</span>`}</td>
      </tr>`).join("") + `</tbody></table>`;
  }
}

function closeDetail() {
  $("#detail-overlay").hidden = true;
  document.body.style.overflow = "";
  state.detail = null;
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
    renderTraktorOptions(link.traktor.playlist);
  } else {
    $("#link-name").value = "";
    $("#link-spotify-url").value = "";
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

function render() {
  if (!state.overview || !state.sources) return;
  renderSummary(state.overview);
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
      else if (!$("#detail-overlay").hidden) closeDetail();
    }
  });
}

wire();
loadAll();
